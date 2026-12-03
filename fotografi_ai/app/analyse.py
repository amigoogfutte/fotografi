"""Fotografi AI: finder ansigter og dyr i et billede og laver et 'fingeraftryk' af hvert, så de kan kendes igen.

Ansigter: SCRFD (det_500m) finder ansigtet, MobileFaceNet (w600k_mbf) laver et 512-tal fingeraftryk.
Dyr:      YOLOX-S finder fugl/kat/hund/hest/får/ko; fingeraftrykket laves af YOLOX' egne indre
          billedtræk i dyrets område plus dyrets farver.
"""

from __future__ import annotations

import base64
import os

import cv2
import numpy as np
import onnx
import onnxruntime as ort
from PIL import Image, ImageOps

MODELLER = os.environ.get("MODELLER", "/modeller")
TRAADE = int(os.environ.get("TRAADE", "1"))

try:
    from pillow_heif import register_heif_opener

    register_heif_opener()
except Exception:  # noqa: BLE001
    pass

DYR = {14: "fugl", 15: "kat", 16: "hund", 17: "hest", 18: "får", 19: "ko"}
ARCFACE_DST = np.array([[38.2946, 51.6963], [73.5318, 51.5014], [56.0252, 71.7366], [41.5493, 92.3655], [70.7299, 92.2041]], dtype=np.float32)


def find_pan(m) -> list[str]:
    """YOLOX-hovedets indgange (billedtræk i 3 størrelser): 1x1-'stem'-lag hvis output går til to 3x3-lag."""
    brugere: dict[str, list] = {}
    for n in m.graph.node:
        for i in n.input:
            brugere.setdefault(i, []).append(n)
    def k(n):
        for a in n.attribute:
            if a.name == "kernel_shape":
                return list(a.ints)
        return None
    ud = []
    for n in m.graph.node:
        if n.op_type != "Conv" or k(n) != [1, 1]:
            continue
        # stem = Conv -> (BN) -> SiLU (Sigmoid+Mul); find aktiveringens output
        t = n.output[0]
        for _ in range(3):
            nxt = brugere.get(t, [])
            convs = [x for x in nxt if x.op_type == "Conv" and k(x) == [3, 3]]
            if len(convs) == 2:
                ud.append(n.input[0])
                break
            mul = [x for x in nxt if x.op_type in ("Mul", "BatchNormalization", "Relu", "Sigmoid")]
            mul = [x for x in mul if x.op_type != "Sigmoid"] or mul
            if not mul:
                break
            t = mul[0].output[0]
    return ud[:3]


def _session(sti: str | bytes) -> ort.InferenceSession:
    o = ort.SessionOptions()
    o.intra_op_num_threads = TRAADE
    o.inter_op_num_threads = 1
    o.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    return ort.InferenceSession(sti, o, providers=["CPUExecutionProvider"])


def _b64(v: np.ndarray) -> str:
    return base64.b64encode(v.astype(np.float16).tobytes()).decode("ascii")


def _nms(bokse: np.ndarray, scorer: np.ndarray, graense: float) -> list[int]:
    x1, y1, x2, y2 = bokse.T
    areal = (x2 - x1 + 1) * (y2 - y1 + 1)
    orden = scorer.argsort()[::-1]
    behold = []
    while orden.size:
        i = orden[0]
        behold.append(int(i))
        xx1 = np.maximum(x1[i], x1[orden[1:]])
        yy1 = np.maximum(y1[i], y1[orden[1:]])
        xx2 = np.minimum(x2[i], x2[orden[1:]])
        yy2 = np.minimum(y2[i], y2[orden[1:]])
        inter = np.maximum(0.0, xx2 - xx1 + 1) * np.maximum(0.0, yy2 - yy1 + 1)
        ovr = inter / (areal[i] + areal[orden[1:]] - inter)
        orden = orden[np.where(ovr <= graense)[0] + 1]
    return behold


class Analyse:
    def __init__(self, modeller: str = MODELLER) -> None:
        self.det = _session(os.path.join(modeller, "det_500m.onnx"))
        self.rec = _session(os.path.join(modeller, "w600k_mbf.onnx"))
        m = onnx.load(os.path.join(modeller, "yolox_s.onnx"))
        self.yolo_traek = find_pan(m)
        if len(self.yolo_traek) != 3:
            raise RuntimeError(f"Kunne ikke finde billedtræk i YOLOX: {self.yolo_traek}")
        for navn in self.yolo_traek:
            m.graph.output.append(onnx.helper.make_empty_tensor_value_info(navn))
        self.yolo = _session(m.SerializeToString())
        self.det_in = self.det.get_inputs()[0].name
        self.det_ud = [o.name for o in self.det.get_outputs()]
        self.rec_in = self.rec.get_inputs()[0].name
        self.yolo_in = self.yolo.get_inputs()[0].name
        self._centre: dict = {}

    # ------------------------------------------------------------ indlæsning
    @staticmethod
    def laes(sti: str, rot: int = 0, maks: int = 1920) -> np.ndarray:
        with Image.open(sti) as im:
            if (im.format or "").upper() == "JPEG":
                im.draft("RGB", (maks, maks))
            im = ImageOps.exif_transpose(im)
            if rot % 360:
                im = im.rotate(-(rot % 360), expand=True)
            im = im.convert("RGB")
            im.thumbnail((maks, maks), Image.BILINEAR)
            return cv2.cvtColor(np.asarray(im), cv2.COLOR_RGB2BGR)

    # ------------------------------------------------------------ ansigter
    def _ankre(self, h: int, w: int, stride: int) -> np.ndarray:
        k = (h, w, stride)
        if k not in self._centre:
            c = np.stack(np.mgrid[:h, :w][::-1], axis=-1).astype(np.float32)
            c = (c * stride).reshape(-1, 2)
            self._centre[k] = np.stack([c] * 2, axis=1).reshape(-1, 2)
        return self._centre[k]

    def ansigter(self, img: np.ndarray, taerskel: float = 0.6, min_str: int = 36) -> list[dict]:
        h, w = img.shape[:2]
        st = 640
        skala = st / max(h, w)
        nh, nw = int(round(h * skala)), int(round(w * skala))
        lille = cv2.resize(img, (nw, nh))
        plade = np.zeros((st, st, 3), dtype=np.uint8)
        plade[:nh, :nw] = lille
        blob = cv2.dnn.blobFromImage(plade, 1.0 / 128, (st, st), (127.5, 127.5, 127.5), swapRB=True)
        ud = self.det.run(self.det_ud, {self.det_in: blob})
        bokse, scorer, punkter = [], [], []
        for i, stride in enumerate((8, 16, 32)):
            s = ud[i].reshape(-1)
            b = ud[i + 3].reshape(-1, 4) * stride
            p = ud[i + 6].reshape(-1, 10) * stride
            c = self._ankre(st // stride, st // stride, stride)
            idx = np.where(s >= taerskel)[0]
            if not len(idx):
                continue
            cc = c[idx]
            bb = np.stack([cc[:, 0] - b[idx, 0], cc[:, 1] - b[idx, 1], cc[:, 0] + b[idx, 2], cc[:, 1] + b[idx, 3]], axis=1)
            pp = np.concatenate([cc[:, None, :] + p[idx].reshape(-1, 5, 2)], axis=0)
            bokse.append(bb)
            scorer.append(s[idx])
            punkter.append(pp)
        if not bokse:
            return []
        bokse = np.concatenate(bokse) / skala
        scorer = np.concatenate(scorer)
        punkter = np.concatenate(punkter) / skala
        ud_ = []
        for i in _nms(bokse, scorer, 0.4):
            x1, y1, x2, y2 = bokse[i]
            if min(x2 - x1, y2 - y1) < min_str:
                continue  # for lille til at kunne kendes
            M = cv2.estimateAffinePartial2D(punkter[i].astype(np.float32), ARCFACE_DST, method=cv2.LMEDS)[0]
            if M is None:
                continue
            ansigt = cv2.warpAffine(img, M, (112, 112), borderValue=0.0)
            b = cv2.dnn.blobFromImage(ansigt, 1.0 / 127.5, (112, 112), (127.5, 127.5, 127.5), swapRB=True)
            e = self.rec.run(None, {self.rec_in: b})[0][0]
            e = e / (np.linalg.norm(e) + 1e-9)
            ud_.append({"boks": [round(float(x1 / w), 4), round(float(y1 / h), 4), round(float(x2 / w), 4), round(float(y2 / h), 4)],
                        "score": round(float(scorer[i]), 3), "str": int(min(x2 - x1, y2 - y1)), "emb": _b64(e)})
        return ud_

    # ------------------------------------------------------------ dyr
    def dyr(self, img: np.ndarray, taerskel: float = 0.5, min_str: int = 40) -> list[dict]:
        h, w = img.shape[:2]
        st = self.yolo.get_inputs()[0].shape[2]
        r = min(st / h, st / w)
        nh, nw = int(h * r), int(w * r)
        plade = np.full((st, st, 3), 114, dtype=np.uint8)
        plade[:nh, :nw] = cv2.resize(img, (nw, nh), interpolation=cv2.INTER_LINEAR)
        blob = plade.transpose(2, 0, 1)[None].astype(np.float32)
        ud = self.yolo.run(None, {self.yolo_in: blob})
        pred, traek = ud[0][0], ud[1:]
        # afkod gitteret
        gitre, skridt = [], []
        for s in (8, 16, 32):
            hs, ws = st // s, st // s
            xv, yv = np.meshgrid(np.arange(ws), np.arange(hs))
            gitre.append(np.stack((xv, yv), 2).reshape(-1, 2))
            skridt.append(np.full((hs * ws, 1), s))
        g = np.concatenate(gitre)
        sk = np.concatenate(skridt)
        xy = (pred[:, :2] + g) * sk
        wh = np.exp(pred[:, 2:4]) * sk
        bokse = np.concatenate([xy - wh / 2, xy + wh / 2], axis=1)
        klasser = list(DYR)
        sc = pred[:, 4:5] * pred[:, 5:]
        dyr_sc = sc[:, klasser]
        bedst = dyr_sc.argmax(1)
        score = dyr_sc[np.arange(len(dyr_sc)), bedst]
        # et dyr tæller kun, hvis dyret er det mest sandsynlige (ikke fx en person i pels)
        idx = np.where((score >= taerskel) & (score >= sc.max(1) * 0.999))[0]
        if not len(idx):
            return []
        b, s, k = bokse[idx], score[idx], bedst[idx]
        resultat = []
        for i in _nms(b, s, 0.45):
            x1, y1, x2, y2 = b[i]
            bx = np.array([max(0, x1), max(0, y1), min(nw, x2), min(nh, y2)]) / r  # i billedets pixels
            if min(bx[2] - bx[0], bx[3] - bx[1]) < min_str:
                continue
            resultat.append({"art": DYR[klasser[k[i]]], "boks": [round(float(bx[0] / w), 4), round(float(bx[1] / h), 4), round(float(bx[2] / w), 4), round(float(bx[3] / h), 4)],
                             "score": round(float(s[i]), 3), "emb": _b64(self._dyr_aftryk(img, bx, [x1, y1, x2, y2], traek))})
        return resultat

    @staticmethod
    def _dyr_aftryk(img: np.ndarray, bx: np.ndarray, boks416: list, traek: list) -> np.ndarray:
        dele = []
        for t, s in zip(traek, (8, 16, 32)):
            f = t[0]
            x1 = int(np.clip(np.floor(boks416[0] / s), 0, f.shape[2] - 1))
            y1 = int(np.clip(np.floor(boks416[1] / s), 0, f.shape[1] - 1))
            x2 = int(np.clip(np.ceil(boks416[2] / s), x1 + 1, f.shape[2]))
            y2 = int(np.clip(np.ceil(boks416[3] / s), y1 + 1, f.shape[1]))
            v = f[:, y1:y2, x1:x2].mean(axis=(1, 2))
            dele.append(v / (np.linalg.norm(v) + 1e-9))
        # farver i dyrets midte (pels)
        x1, y1, x2, y2 = bx.astype(int)
        cx1, cy1 = x1 + (x2 - x1) // 6, y1 + (y2 - y1) // 6
        cx2, cy2 = x2 - (x2 - x1) // 6, y2 - (y2 - y1) // 6
        udsnit = img[max(0, cy1):max(cy1 + 1, cy2), max(0, cx1):max(cx1 + 1, cx2)]
        hsv = cv2.cvtColor(udsnit, cv2.COLOR_BGR2HSV)
        hist = cv2.calcHist([hsv], [0, 1, 2], None, [8, 4, 4], [0, 180, 0, 256, 0, 256]).flatten()
        hist = np.sqrt(hist / (hist.sum() + 1e-9))
        dele.append(hist / (np.linalg.norm(hist) + 1e-9))
        v = np.concatenate([dele[0] * 0.8, dele[1], dele[2], dele[3] * 1.2])
        return v / (np.linalg.norm(v) + 1e-9)

    # ------------------------------------------------------------ samlet
    def analyser(self, sti: str, rot: int = 0) -> dict:
        img = self.laes(sti, rot)
        return {"ansigter": self.ansigter(img), "dyr": self.dyr(img), "w": int(img.shape[1]), "h": int(img.shape[0])}

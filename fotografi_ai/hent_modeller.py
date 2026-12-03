import io, os, urllib.request, zipfile

M = os.environ.get("MODELLER", "/modeller")
os.makedirs(M, exist_ok=True)

def hent(url):
    print("Henter", url, flush=True)
    with urllib.request.urlopen(url, timeout=600) as r:
        return r.read()

z = zipfile.ZipFile(io.BytesIO(hent("https://github.com/deepinsight/insightface/releases/download/v0.7/buffalo_s.zip")))
for navn in ("det_500m.onnx", "w600k_mbf.onnx"):
    kandidat = [n for n in z.namelist() if n.endswith(navn)][0]
    open(os.path.join(M, navn), "wb").write(z.read(kandidat))
open(os.path.join(M, "yolox_s.onnx"), "wb").write(hent("https://github.com/Megvii-BaseDetection/YOLOX/releases/download/0.1.1rc0/yolox_s.onnx"))
for f in sorted(os.listdir(M)):
    print(f, os.path.getsize(os.path.join(M, f)), flush=True)

"""Puts the Chinese-to-English translation model and the font for PDF exports into a folder (default: this one).

Runs while the Docker image is built. Files already present and correct are kept, and a broken download
continues where it stopped. The model is OPUS-MT zh-en by Helsinki-NLP, licence CC BY 4.0, converted to
CTranslate2 int8 by Second-Dawn-Lab: https://huggingface.co/Helsinki-NLP/opus-mt-zh-en
The font is Noto Sans SC by Google, SIL Open Font License 1.1.
"""
import concurrent.futures as cf
import hashlib
import os
import pathlib
import sys
import time
import zipfile

import httpx

URL = ("https://huggingface.co/Second-Dawn-Lab/owll-language-packs/resolve/"
       "d024a4c5340ae7a4d73d28482579b43afc0fc238/opus-mt-zh-en-ct2-int8.zip")
ARCHIVE, SIZE = "opus-mt-zh-en-ct2-int8.zip", 70737031
ARCHIVE_SHA = "1b8522dc3dc578654b58c661d5b6ae249c7c36200b863e1d64859ef8565050fd"
FILES = {  # sha256 of each file in the archive that is needed
    "config.json": "72901fbd8abd89fb5cf4a388f26fc681f5c4c58a1e1a88b30b879f107270e7ee",
    "model.bin": "e4955858cae9542bef37424a9b79720e3db2f32501fe62264c0cd3eac6319777",
    "shared_vocabulary.json": "55d071d6c63a2dab993f00e77077eca76573ac6964990e2e80de7462344401fb",
    "source.spm": "e27a3a1b539f4959ec72ea60e453f49156289f95d4e6000b29332efc45616203",
    "target.spm": "6a881f4717cd7265f53fea54fd3dc689c767c05338fac7a4590f3088cb2d7855",
}
FONT_URL = ("https://raw.githubusercontent.com/google/fonts/a85815a42757630ce188fdad368c2dfc444d4773/"
            "ofl/notosanssc/NotoSansSC%5Bwght%5D.ttf")
FONT, FONT_SIZE = "NotoSansSC.ttf", 17772300
FONT_SHA = "a3041811a78c361b1de50f953c805e0244951c21c5bd412f7232ef0d899af0da"
WEIGHTS = {"NotoSansSC-Regular.ttf": 400, "NotoSansSC-Bold.ttf": 700}  # made from the font above
PART = 1 << 20


def digest(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while b := f.read(1 << 20):
            h.update(b)
    return h.hexdigest()


def part(url, path, start, end):
    """Fetch one piece, adding to what an earlier try left behind."""
    wrong = None
    for attempt in range(30):
        have = path.stat().st_size if path.exists() else 0
        if have == end - start:
            return
        try:
            with httpx.stream("GET", url, headers={"Range": f"bytes={start + have}-{end - 1}"},
                              follow_redirects=True, timeout=20) as r:
                if r.status_code != 206:
                    raise OSError(f"HTTP {r.status_code}")
                with open(path, "ab") as f:
                    for b in r.iter_bytes():
                        f.write(b)
        except (httpx.HTTPError, OSError) as e:
            wrong = e
            time.sleep(min(attempt, 10))
    raise SystemExit(f"Could not download {url}: {wrong!r}")


def fetch(folder, name, size, sha, url):
    path = folder / name
    if path.exists() and digest(path) == sha:
        return print(f"{name}: already here", flush=True)
    pieces = [(folder / f"{name}.part{i}", s, min(s + PART, size)) for i, s in enumerate(range(0, size, PART))]
    with cf.ThreadPoolExecutor(16) as ex:
        for n, _ in enumerate(ex.map(lambda p: part(url, *p), pieces), 1):
            if len(pieces) > 1 and n % 10 == 0:
                print(f"{name}: {n * 100 // len(pieces)}%", flush=True)
    whole = folder / f"{name}.new"
    with open(whole, "wb") as out:
        for p, _, _ in pieces:
            out.write(p.read_bytes())
    for p, _, _ in pieces:
        p.unlink()
    if digest(whole) != sha:
        whole.unlink()
        raise SystemExit(f"{name}: the download does not match its checksum")
    os.replace(whole, path)
    print(f"{name}: downloaded", flush=True)


def ready(folder):
    return all((folder / n).is_file() and digest(folder / n) == sha for n, sha in FILES.items())


def get_model(folder):
    if ready(folder):
        return print("The translation model is already here")
    fetch(folder, ARCHIVE, SIZE, ARCHIVE_SHA, URL)
    with zipfile.ZipFile(folder / ARCHIVE) as z:
        for n in FILES:
            z.extract(n, folder)
    if not ready(folder):
        raise SystemExit("The unpacked model does not match its checksums")
    (folder / ARCHIVE).unlink()
    print("The translation model is ready")


def get_font(folder):
    """The download holds every weight in one file, which PDF files cannot use: save the two needed weights."""
    if all((folder / n).is_file() for n in WEIGHTS):
        return print("The font is already here")
    from fontTools.ttLib import TTFont
    from fontTools.varLib import instancer
    fetch(folder, FONT, FONT_SIZE, FONT_SHA, FONT_URL)
    for n, weight in WEIGHTS.items():
        instancer.instantiateVariableFont(TTFont(folder / FONT), {"wght": weight}).save(folder / f"{n}.new")
        os.replace(folder / f"{n}.new", folder / n)
    (folder / FONT).unlink()
    print("The font is ready")


if __name__ == "__main__":
    target = pathlib.Path(sys.argv[1]) if len(sys.argv) > 1 else pathlib.Path(__file__).resolve().parent
    target.mkdir(parents=True, exist_ok=True)
    get_model(target)
    get_font(target)

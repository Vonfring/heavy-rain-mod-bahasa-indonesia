"""Patcher Mod Bahasa Indonesia untuk Heavy Rain (Steam, PC).

Membaca file asli dari arsip game milik pemain, menerapkan patch selisih byte (hr_id_patch.bin),
mengompresi ulang (segs), lalu menulis kembali ke arsip dan memperbarui indeks .idx dan .idm.
Bahasa Indonesia ditaruh di slot bahasa Danish (pilih "INDO" untuk Subtitle dan Menu).

Format hr_id_patch.bin (dikompresi lzma):
  'HRIDPATCH1' | u32 panjang header | header JSON | blob rentang byte
Header: versi, per arsip (sha1 idx/idm asli & hasil, ukuran paket), daftar item
  item: arsip, entri [[indeks, tipe, fid]], sha1 & ukuran asli, segs?, rentang [[offset, panjang]],
        posisi blob, sha1 hasil dekompresi, sha1 & ukuran hasil kompresi

Pemakaian: HeavyRain-Indonesia-Patcher.exe  (atau: python hr_patcher.py [--game <folder>] [--patch <file>])
"""
import os, sys, json, lzma, struct, hashlib, shutil, subprocess, argparse, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import segs
from bigfile import Index, Idm, align

MAGIC = b"HRIDPATCH1"
MARKER = "HR_ID_PATCH.json"
BACKUP_DIR = "HR_ID_BACKUP"
ARCHIVES = {"BigFile": os.path.join("Resources", "BigFile_WIN.idx"),
            "GameData": os.path.join("Resources", "GameData", "GameData_WIN.idx")}

IO_CHUNK = 4 << 20        # baca/tulis maksimal 4 MB sekali jalan (Windows bisa menolak operasi sangat besar dengan "Invalid argument")
IO_RETRY = 3

def sha1(b): return hashlib.sha1(b).hexdigest()

def log_error(text):
    base = os.path.dirname(os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__))
    for d in (base, os.getcwd(), os.environ.get("TEMP", base)):
        try:
            p = os.path.join(d, "HR_ID_error.log")
            with open(p, "a", encoding="utf-8") as fh: fh.write(time.strftime("[%Y-%m-%d %H:%M:%S] ") + text + "\n")
            return p
        except OSError: pass
    return None

def progress(msg):
    try: print(msg, end="", flush=True)
    except OSError: pass

def read_at(path, off, n):
    """Baca n byte dari posisi off, per potongan kecil, dengan beberapa kali coba ulang."""
    out = bytearray()
    with open(path, "rb", buffering=0) as fh:
        while len(out) < n:
            want = min(IO_CHUNK, n - len(out))
            for attempt in range(IO_RETRY):
                try:
                    fh.seek(off + len(out)); b = fh.read(want); break
                except OSError:
                    if attempt == IO_RETRY - 1: raise
                    time.sleep(1)
            if not b: raise OSError(f"{os.path.basename(path)}: file lebih pendek dari yang diharapkan (offset {off}, {n} byte)")
            out += b
    return bytes(out)

def write_at(fh, off, data):
    """Tulis data ke fh (dibuka 'r+b', buffering=0) mulai posisi off. Bila gagal, ukuran potongan
    dikecilkan bertahap (4 MB -> 1 MB -> 64 KB -> 4 KB) sebelum menyerah."""
    mv = memoryview(data); pos = 0; chunk = IO_CHUNK
    while pos < len(mv):
        last = None
        for attempt in range(IO_RETRY + 3):
            try:
                fh.seek(off + pos); n = fh.write(mv[pos:pos + chunk]); break
            except OSError as e:
                last = e
                if attempt >= 1 and chunk > 4096: chunk = max(4096, chunk // 4 if chunk > 65536 else 4096)
                time.sleep(0.5)
        else:
            raise OSError(last.errno, f"{last.strerror} [tulis di offset {off + pos}, potongan {chunk} byte]") from last
        pos += n

def ensure_size(fh, size):
    """Perpanjang file ke 'size' byte sebelum ditulis (SetEndOfFile), supaya penulisan di akhir file tidak perlu memperpanjang file."""
    cur = os.fstat(fh.fileno()).st_size
    if cur >= size: return "sudah cukup"
    try:
        fh.truncate(size); return "truncate"
    except OSError:
        pass
    for attempt in range(IO_RETRY):
        try:
            fh.seek(size - 1); fh.write(b"\0"); return "tulis byte terakhir"
        except OSError as e:
            if attempt == IO_RETRY - 1:
                raise OSError(e.errno, f"{e.strerror} [gagal memperpanjang file dari {cur} ke {size} byte]") from e
            time.sleep(1)

def diag_info(path):
    """Informasi untuk log: ukuran file, atribut, sisa disk, sistem berkas."""
    out = []
    try: out.append(f"ukuran_file={os.path.getsize(path)}")
    except OSError as e: out.append(f"ukuran_file=?({e})")
    try: out.append(f"atribut={getattr(os.stat(path), 'st_file_attributes', None)}")
    except OSError: pass
    try: out.append(f"sisa_disk={shutil.disk_usage(os.path.dirname(path)).free}")
    except OSError: pass
    try:
        if os.name == "nt":
            import ctypes
            buf = ctypes.create_unicode_buffer(64)
            root = os.path.splitdrive(os.path.abspath(path))[0] + "\\"
            if ctypes.windll.kernel32.GetVolumeInformationW(root, None, 0, None, None, None, buf, 64): out.append(f"sistem_berkas={buf.value}")
    except Exception: pass
    return ", ".join(out)

def open_rw(path): return open(path, "r+b", buffering=0)
def file_sha1(p):
    h = hashlib.sha1()
    with open(p, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""): h.update(chunk)
    return h.hexdigest()

# ---------- format patch ----------
def load_patch(path):
    d = lzma.decompress(open(path, "rb").read())
    assert d[:len(MAGIC)] == MAGIC, "file patch tidak valid"
    n = struct.unpack(">I", d[len(MAGIC):len(MAGIC) + 4])[0]
    p = len(MAGIC) + 4
    header = json.loads(d[p:p + n].decode("utf-8"))
    return header, memoryview(d)[p + n:]

def apply_ranges(raw, item, blob):
    out = bytearray(raw)
    pos = item["blob"]
    for off, ln in item["rng"]:
        out[off:off + ln] = blob[pos:pos + ln]; pos += ln
    return bytes(out)

def build_new(orig, item, blob):
    """Bytes asli satu file -> bytes hasil patch (terkompresi bila aslinya segs). Diverifikasi sha1."""
    raw = segs.decompress(orig) if item["segs"] else orig
    new_raw = apply_ranges(raw, item, blob)
    if sha1(new_raw) != item["rsha"]: raise ValueError("hasil patch tidak cocok (rsha)")
    return segs.compress(new_raw) if item["segs"] else new_raw

# ---------- penempatan (identik dengan tools/repack.py) ----------
def slot_capacity(ix, pkg_sizes):
    cap, by_pkg = {}, {}
    for e in ix.used_entries(): by_pkg.setdefault(e.pkg, []).append(e)
    for pkg, es in by_pkg.items():
        es.sort(key=lambda e: e.offset)
        end = pkg_sizes[str(pkg)]
        for a, b in zip(es, es[1:] + [None]):
            cap[a.i] = (b.offset if b else end) - a.offset
    return cap

def plan_layout(ix, pkg_sizes, items):
    """Tentukan posisi tulis tiap entri. Mengubah entri di ix (offset/size/pkg).
    Kembalikan daftar (item, entri, pkg, offset_tulis, inplace, nilai_lama) dan pembaruan idm."""
    cap = slot_capacity(ix, pkg_sizes)
    last_pkg = max(e.pkg for e in ix.used_entries())
    append_pos = pkg_sizes[str(last_pkg)]
    writes, idm_updates = [], []
    for it in items:
        for i, typ, fid in it["ents"]:
            e = ix.entries[i]
            assert (e.type, e.fid) == (typ, fid), "indeks arsip tidak cocok"
            old = (e.pkg, e.offset, e.size)
            if it["csize"] <= cap[e.i]:
                writes.append((it, e.i, e.pkg, e.offset, True, old))
                idm_updates.append((e.type, e.fid, e.offset, e.size, e.offset, it["csize"], e.pkg))
                e.size = it["csize"]
            else:
                pos = align(append_pos)
                writes.append((it, e.i, last_pkg, pos, False, old))
                idm_updates.append((e.type, e.fid, e.offset, e.size, pos, it["csize"], last_pkg))
                e.pkg, e.offset, e.size = last_pkg, pos, it["csize"]
                append_pos = pos + it["csize"]
    return writes, idm_updates

def idx_bytes(ix):
    out = bytearray(ix.header)
    for e in ix.entries: out += struct.pack(">7I", *e.vals())
    return bytes(out + ix.tail)

# ---------- folder game ----------
def steam_libraries():
    roots = []
    try:
        import winreg
        for hive, key in ((winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam"),
                          (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam")):
            try:
                with winreg.OpenKey(hive, key) as k:
                    for name in ("SteamPath", "InstallPath"):
                        try: roots.append(winreg.QueryValueEx(k, name)[0])
                        except OSError: pass
            except OSError: pass
    except ImportError: pass
    libs = []
    for r in roots:
        libs.append(r)
        vdf = os.path.join(r, "steamapps", "libraryfolders.vdf")
        if os.path.exists(vdf):
            for line in open(vdf, encoding="utf-8", errors="ignore"):
                parts = line.strip().split('"')
                if len(parts) >= 4 and parts[1] == "path": libs.append(parts[3].replace("\\\\", "\\"))
    return libs

def is_game_dir(d):
    return d and all(os.path.exists(os.path.join(d, p)) for p in ARCHIVES.values())

def find_game():
    here = os.path.dirname(os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__))
    cands = [here, os.path.dirname(here), os.getcwd()]
    cands += [os.path.join(l, "steamapps", "common", "Heavy Rain") for l in steam_libraries()]
    for c in cands:
        if is_game_dir(c): return os.path.normpath(c)
    return None

def game_running():
    try:
        out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq HeavyRain.exe"], capture_output=True, text=True).stdout
        return "HeavyRain.exe" in out
    except OSError:
        return False

# ---------- status ----------
def status(game, header):
    """'asli' / 'terpasang' / 'lain' per arsip -> ringkasan."""
    st = {}
    for arch, rel in ARCHIVES.items():
        idx = os.path.join(game, rel); h = file_sha1(idx); a = header["archives"][arch]
        st[arch] = "asli" if h == a["idx_sha1"] else "terpasang" if h == a["idx_new_sha1"] else "lain"
    vals = set(st.values())
    return vals.pop() if len(vals) == 1 else "campuran"

# ---------- pasang ----------
def install(game, header, blob, backup):
    res = os.path.join(game, "Resources")
    bdir = os.path.join(res, BACKUP_DIR)
    plans = {}
    print("\n[1/3] Memeriksa file game ...")
    for arch, rel in ARCHIVES.items():
        a = header["archives"][arch]; idx_path = os.path.join(game, rel)
        ix = Index(idx_path)
        for pkg, size in a["pkg_sizes"].items():
            if os.path.getsize(ix.package_path(int(pkg))) != size:
                raise SystemExit(f"Ukuran {os.path.basename(ix.package_path(int(pkg)))} berbeda dari versi yang didukung.\n"
                                 "Jalankan 'Verify integrity of game files' di Steam lalu coba lagi.")
        items = [it for it in header["items"] if it["arch"] == arch]
        writes, idm_updates = plan_layout(ix, a["pkg_sizes"], items)
        plans[arch] = (idx_path, ix, writes, idm_updates)
        orig_ix = Index(idx_path)
        for k, (it, ei, *_rest) in enumerate(writes):
            e = orig_ix.entries[ei]
            cur = read_at(ix.package_path(e.pkg), e.offset, e.size)
            if e.size != it["osize"] or sha1(cur) != it["osha"]:
                raise SystemExit(f"File game {it['name']} tidak cocok dengan versi yang didukung.\n"
                                 "Jalankan 'Verify integrity of game files' di Steam lalu coba lagi.")
            progress(f"\r  {arch}: {k + 1}/{len(writes)}")
        print()
    if backup:
        need = sum(w[5][2] for p in plans.values() for w in p[2] if w[4])
        free = shutil.disk_usage(res).free
        if free < need + (500 << 20):
            raise SystemExit(f"Ruang disk kurang untuk backup ({need >> 20} MB dibutuhkan, {free >> 20} MB tersedia).")
        os.makedirs(bdir, exist_ok=True)
    print("[2/3] Memasang patch (beberapa menit) ...")
    t0 = time.time()
    ctx = "mulai"; ix_for_diag = next(iter(plans.values()))[1]
    try:
        for arch, (idx_path, ix, writes, idm_updates) in plans.items():
            a = header["archives"][arch]; ix_for_diag = ix
            journal = None
            if backup:
                shutil.copyfile(idx_path, os.path.join(bdir, arch + ".idx"))
                shutil.copyfile(idx_path[:-4] + ".idm", os.path.join(bdir, arch + ".idm"))
                with open(os.path.join(bdir, arch + ".json"), "w") as jf: json.dump({"pkg_sizes": a["pkg_sizes"]}, jf)
                journal = open(os.path.join(bdir, arch + ".journal"), "wb")
            cache = {}
            try:
                need_size = {}
                for it, ei, pkg, off, inplace, old in writes:
                    if not inplace: need_size[pkg] = max(need_size.get(pkg, 0), off + it["csize"])
                for pkg, size in need_size.items():
                    ctx = f"{arch}: memperpanjang {os.path.basename(ix.package_path(pkg))} ke {size} byte"
                    cache[pkg] = open_rw(ix.package_path(pkg))
                    how = ensure_size(cache[pkg], size)
                    print(f"  {os.path.basename(ix.package_path(pkg))}: diperpanjang ({how})")
                for k, (it, ei, pkg, off, inplace, old) in enumerate(writes):
                    opkg, ooff, osize = old
                    ctx = f"{arch} #{k + 1}/{len(writes)} '{it['name']}' (baca pkg{opkg}@{ooff}+{osize}, tulis pkg{pkg}@{off}+{it['csize']}, {'di tempat' if inplace else 'ditambahkan'})"
                    orig = read_at(ix.package_path(opkg), ooff, osize)
                    new = build_new(orig, it, blob)
                    if len(new) != it["csize"] or sha1(new) != it["csha"]: raise SystemExit(f"Gagal membangun {it['name']}")
                    if inplace and backup:
                        # catat data asli ke jurnal & paksa tertulis ke disk SEBELUM ditimpa
                        # simpan seluruh area yang akan ditimpa (data baru bisa lebih besar dari data asli, masuk ke celah slot)
                        jn = max(osize, it["csize"])
                        jdata = orig if jn == osize else orig + read_at(ix.package_path(opkg), ooff + osize, jn - osize)
                        journal.write(struct.pack(">III", opkg, ooff, jn))
                        for s in range(0, len(jdata), IO_CHUNK): journal.write(jdata[s:s + IO_CHUNK])
                        journal.flush(); os.fsync(journal.fileno())
                    if pkg not in cache: cache[pkg] = open_rw(ix.package_path(pkg))
                    write_at(cache[pkg], off, new)
                    progress(f"\r  {arch}: {k + 1}/{len(writes)}")
            finally:
                for f in cache.values():
                    try: f.close()
                    except OSError: pass
                if journal: journal.close()
            with open(idx_path, "wb") as fh: fh.write(idx_bytes(ix))
            idm = Idm(idx_path[:-4] + ".idm")
            for u in idm_updates: idm.update(*u)
            idm.write()
            print()
    except BaseException as ex:
        if isinstance(ex, KeyboardInterrupt): print("\nDibatalkan.")
        else:
            import traceback
            dg = ""
            try:
                import re
                m = re.search(r"tulis pkg(\d+)@", ctx) or re.search(r"memperpanjang (\S+) ke", ctx)
                if m:
                    pk = ix_for_diag.package_path(int(m.group(1))) if m.group(1).isdigit() else os.path.join(os.path.dirname(ix_for_diag.package_path(0)), m.group(1))
                    dg = "\nDiagnostik: " + diag_info(pk)
            except Exception: pass
            p = log_error(f"Gagal saat memasang. Konteks: {ctx}{dg}\n" + traceback.format_exc())
            print(f"\n\nGagal saat memasang: {ex!r}\n  Konteks: {ctx}" + (f"\n  Rincian error disimpan di: {p}" if p else ""))
        if backup:
            print("\nMengembalikan file game ke kondisi asli dari backup ...")
            try: restore(game)
            except Exception as e2: print("Pengembalian otomatis gagal:", repr(e2),
                                          "\nJalankan 'Verify integrity of game files' di Steam.")
        else:
            print("\nBackup tidak dibuat, jadi file game mungkin setengah terpasang.\n"
                  "Jalankan 'Verify integrity of game files' di Steam sebelum mencoba lagi.")
        raise SystemExit("Pemasangan dibatalkan.")
    print(f"[3/3] Verifikasi ... ({time.time() - t0:.0f} detik)")
    ok = True
    for arch, (idx_path, ix, writes, _) in plans.items():
        a = header["archives"][arch]
        if file_sha1(idx_path) != a["idx_new_sha1"] or file_sha1(idx_path[:-4] + ".idm") != a["idm_new_sha1"]: ok = False
        for it, ei, pkg, off, *_ in writes:
            if sha1(read_at(ix.package_path(pkg), off, it["csize"])) != it["csha"]: ok = False
    with open(os.path.join(res, MARKER), "w") as mf:
        json.dump({"versi": header["version"], "tanggal": time.strftime("%Y-%m-%d %H:%M"), "backup": backup}, mf, indent=1)
    if not ok: raise SystemExit("Verifikasi GAGAL. Copot patch atau jalankan 'Verify integrity of game files' di Steam.")
    print("\nSelesai! Buka game -> menu Language/Bahasa, lalu pilih DANISH untuk Subtitle dan Menu.\n"
          "Setelah menu berganti ke bahasa Indonesia, pilihan itu akan tertulis INDO.")

# ---------- copot / pulihkan ----------
def restore(game):
    """Kembalikan file game dari folder backup (juga untuk pemasangan yang gagal di tengah jalan).
    Mengembalikan True bila ada arsip yang dipulihkan."""
    res = os.path.join(game, "Resources"); bdir = os.path.join(res, BACKUP_DIR)
    if not os.path.isdir(bdir): return False
    done = 0
    for arch, rel in ARCHIVES.items():
        b_idx, b_idm, b_json = (os.path.join(bdir, arch + e) for e in (".idx", ".idm", ".json"))
        if not all(os.path.exists(p) for p in (b_idx, b_idm, b_json)): continue   # arsip ini belum sempat disentuh
        idx_path = os.path.join(game, rel); ix = Index(b_idx)
        ix.base = os.path.splitext(idx_path)[0]
        jp = os.path.join(bdir, arch + ".journal")
        if os.path.exists(jp):
            with open(jp, "rb") as fh:
                while True:
                    head = fh.read(12)
                    if len(head) < 12: break
                    pkg, off, n = struct.unpack(">III", head)
                    with open_rw(ix.package_path(pkg)) as pf:
                        pos = 0
                        while pos < n:
                            chunk = fh.read(min(IO_CHUNK, n - pos))
                            if not chunk: break           # catatan terpotong: data aslinya belum sempat ditimpa
                            write_at(pf, off + pos, chunk); pos += len(chunk)
                        os.fsync(pf.fileno())
        with open(b_json) as jf: meta = json.load(jf)
        for pkg, size in meta["pkg_sizes"].items():
            p = ix.package_path(int(pkg))
            if os.path.getsize(p) > size:
                with open(p, "r+b") as pf: pf.truncate(size)
        shutil.copyfile(b_idx, idx_path)
        shutil.copyfile(b_idm, idx_path[:-4] + ".idm")
        print(f"  {arch}: dipulihkan")
        done += 1
    shutil.rmtree(bdir)
    if os.path.exists(os.path.join(res, MARKER)): os.remove(os.path.join(res, MARKER))
    return done > 0

def uninstall(game):
    if not restore(game):
        print("\nTidak ada backup. Untuk mengembalikan game ke bahasa asli:\n"
              "  Steam -> klik kanan Heavy Rain -> Properties -> Installed Files -> Verify integrity of game files")
        return
    print("\nPatch dicopot, game kembali seperti semula.")

# ---------- antarmuka ----------
def ask(prompt, default="y"):
    a = input(prompt).strip().lower()
    return (a or default).startswith("y")

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--game"); ap.add_argument("--patch")
    a = ap.parse_args()
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    patch_path = a.patch or os.path.join(base, "hr_id_patch.bin")
    header, blob = load_patch(patch_path)
    print(f"=== Heavy Rain - Mod Bahasa Indonesia v{header['version']} ===\n")
    game = a.game or find_game()
    while not is_game_dir(game):
        game = input("Folder Heavy Rain tidak ditemukan. Tempel path foldernya\n"
                     "(contoh: C:\\Program Files (x86)\\Steam\\steamapps\\common\\Heavy Rain): ").strip().strip('"')
    print("Folder game:", game)
    res = os.path.join(game, "Resources")
    if os.path.isdir(os.path.join(res, BACKUP_DIR)) and not os.path.exists(os.path.join(res, MARKER)):
        if game_running(): raise SystemExit("Tutup Heavy Rain dulu, lalu jalankan patcher lagi.")
        print("\nDitemukan sisa pemasangan sebelumnya yang gagal. Mengembalikan file game dari backup ...")
        restore(game); print("Selesai dipulihkan.\n")
    st = status(game, header)
    print("Status     :", {"asli": "belum terpasang", "terpasang": "SUDAH terpasang",
                           "lain": "file game berbeda / versi lain", "campuran": "sebagian terpasang"}[st])
    print("\n[1] Pasang bahasa Indonesia\n[2] Copot (kembalikan ke asli)\n[3] Keluar")
    pick = input("Pilih: ").strip()
    if pick not in ("1", "2"): return
    if game_running(): raise SystemExit("Tutup Heavy Rain dulu, lalu jalankan patcher lagi.")
    if pick == "1":
        if st == "terpasang": print("Patch sudah terpasang."); return
        if st != "asli":
            raise SystemExit("File game tidak dalam kondisi asli. Jalankan 'Verify integrity of game files' di Steam "
                             "(atau copot patch lama), lalu coba lagi.")
        backup = ask("Simpan backup agar bisa dicopot tanpa internet? Butuh +-1,5 GB ruang disk [Y/n]: ")
        install(game, header, blob, backup)
    else:
        uninstall(game)

if __name__ == "__main__":
    try:
        main()
    except SystemExit as e:
        if e.code not in (None, 0): print("\n" + str(e.code))
    except Exception as e:
        import traceback
        p = log_error(traceback.format_exc())
        print("\nTerjadi kesalahan:", repr(e))
        if p: print("Rincian disimpan di:", p)
    if getattr(sys, "frozen", False): input("\nTekan Enter untuk keluar...")

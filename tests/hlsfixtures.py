"""Build HLS test streams on disk and serve them over HTTP/1.1."""
import functools
import http.server
import os
import random
import socketserver
import subprocess
import threading

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes


def _enc(data, key, iv):
    p = padding.PKCS7(128).padder()
    data = p.update(data) + p.finalize()
    e = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    return e.update(data) + e.finalize()


def build_synthetic(root):
    """Random-byte 'segments' (exact byte checks), plain + AES-128 + byte-range."""
    rnd = random.Random(7)
    segs = [rnd.randbytes(rnd.randint(150_000, 400_000)) for _ in range(12)]
    expected = b"".join(segs)
    os.makedirs(os.path.join(root, "plain"))
    os.makedirs(os.path.join(root, "enc", "keys"))
    lines = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:2", "#EXT-X-MEDIA-SEQUENCE:0"]
    for i, s in enumerate(segs):
        open(os.path.join(root, "plain", f"s{i}.ts"), "wb").write(s)
        lines += ["#EXTINF:2.0,", f"s{i}.ts"]
    open(os.path.join(root, "plain", "index.m3u8"), "w").write("\n".join(lines + ["#EXT-X-ENDLIST", ""]))

    key = rnd.randbytes(16)
    open(os.path.join(root, "enc", "keys", "k.bin"), "wb").write(key)
    seq0 = 100
    lines = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:2", f"#EXT-X-MEDIA-SEQUENCE:{seq0}"]
    explicit_iv = rnd.randbytes(16)
    for i, s in enumerate(segs):
        if i == 0:   # first half: explicit IV
            lines.append(f'#EXT-X-KEY:METHOD=AES-128,URI="keys/k.bin",IV=0x{explicit_iv.hex()}')
        if i == 6:   # second half: IV = media sequence number
            lines.append('#EXT-X-KEY:METHOD=AES-128,URI="keys/k.bin"')
        iv = explicit_iv if i < 6 else (seq0 + i).to_bytes(16, "big")
        open(os.path.join(root, "enc", f"c{i}.ts"), "wb").write(_enc(s, key, iv))
        lines += ["#EXTINF:2.0,", f"c{i}.ts"]
    open(os.path.join(root, "enc", "index.m3u8"), "w").write("\n".join(lines + ["#EXT-X-ENDLIST", ""]))

    # master: picks the 1280x720 variant (enc), not the small one (plain)
    open(os.path.join(root, "master.m3u8"), "w").write(
        "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=300000,RESOLUTION=320x180\nplain/index.m3u8\n"
        "#EXT-X-STREAM-INF:BANDWIDTH=2500000,RESOLUTION=1280x720\nenc/index.m3u8\n")
    # one file, segments addressed by byte range
    open(os.path.join(root, "big.ts"), "wb").write(expected)
    lines, off = ["#EXTM3U", "#EXT-X-VERSION:4", "#EXT-X-TARGETDURATION:2"], 0
    for i, s in enumerate(segs):
        lines += ["#EXTINF:2.0,", f"#EXT-X-BYTERANGE:{len(s)}@{off}" if i % 2 == 0 else f"#EXT-X-BYTERANGE:{len(s)}", "big.ts"]
        off += len(s)
    open(os.path.join(root, "ranges.m3u8"), "w").write("\n".join(lines + ["#EXT-X-ENDLIST", ""]))
    open(os.path.join(root, "live.m3u8"), "w").write("#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXTINF:2.0,\nplain/s0.ts\n")
    open(os.path.join(root, "drm.m3u8"), "w").write(
        '#EXTM3U\n#EXT-X-KEY:METHOD=SAMPLE-AES,URI="skd://x"\n#EXTINF:2.0,\nplain/s0.ts\n#EXT-X-ENDLIST\n')
    return expected


def build_real(root):
    """Real video made by ffmpeg: AES-128 TS, fragmented MP4, and separate audio."""
    def ff(*args):
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", *args], check=True)
    src = ["-f", "lavfi", "-i", "testsrc=duration=4:size=320x240:rate=25",
           "-f", "lavfi", "-i", "sine=frequency=440:duration=4"]
    enc = os.path.join(root, "real_enc")
    os.makedirs(enc)
    key = os.urandom(16)
    open(os.path.join(enc, "enc.key"), "wb").write(key)
    open(os.path.join(enc, "keyinfo"), "w").write(f"enc.key\n{os.path.join(enc, 'enc.key')}\n")
    ff(*src, "-c:v", "libx264", "-preset", "ultrafast", "-g", "25", "-keyint_min", "25", "-sc_threshold", "0", "-c:a", "aac", "-f", "hls", "-hls_time", "1",
       "-hls_playlist_type", "vod", "-hls_key_info_file", os.path.join(enc, "keyinfo"),
       "-hls_segment_filename", os.path.join(enc, "seg%03d.ts"), os.path.join(enc, "index.m3u8"))
    fm = os.path.join(root, "real_fmp4")
    os.makedirs(fm)
    ff(*src, "-c:v", "libx264", "-preset", "ultrafast", "-g", "25", "-keyint_min", "25", "-sc_threshold", "0", "-c:a", "aac", "-f", "hls", "-hls_time", "1",
       "-hls_playlist_type", "vod", "-hls_segment_type", "fmp4",
       "-hls_segment_filename", os.path.join(fm, "seg%03d.m4s"), os.path.join(fm, "index.m3u8"))
    sep = os.path.join(root, "real_sep")
    os.makedirs(os.path.join(sep, "v"))
    os.makedirs(os.path.join(sep, "a"))
    ff(*src[:4], "-c:v", "libx264", "-preset", "ultrafast", "-g", "25", "-keyint_min", "25", "-sc_threshold", "0", "-f", "hls", "-hls_time", "1",
       "-hls_playlist_type", "vod", os.path.join(sep, "v", "index.m3u8"))
    ff(*src[4:], "-c:a", "aac", "-f", "hls", "-hls_time", "1", "-hls_playlist_type", "vod",
       os.path.join(sep, "a", "index.m3u8"))
    open(os.path.join(sep, "master.m3u8"), "w").write(
        '#EXTM3U\n#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="English",DEFAULT=YES,URI="a/index.m3u8"\n'
        '#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=320x240,AUDIO="aud"\nv/index.m3u8\n')


class _Quiet(http.server.SimpleHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass


class _Srv(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def handle_error(self, *a):
        pass


def serve_dir(root):
    srv = _Srv(("127.0.0.1", 0), functools.partial(_Quiet, directory=root))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def build_dash(root):
    """Real DASH from ffmpeg (SegmentTemplate with a timeline, and with $Number$),
    plus hand-written manifests for SegmentList, SegmentBase and refusals."""
    def ff(*args):
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", *args], check=True)
    src = ["-f", "lavfi", "-i", "testsrc=duration=4:size=320x240:rate=25",
           "-f", "lavfi", "-i", "sine=frequency=440:duration=4"]
    for name, timeline in (("dash_timeline", "1"), ("dash_number", "0")):
        d = os.path.join(root, name)
        os.makedirs(d)
        ff(*src, "-map", "0:v", "-map", "1:a", "-c:v", "libx264", "-preset", "ultrafast", "-g", "25", "-keyint_min", "25", "-sc_threshold", "0", "-c:a", "aac",
           "-f", "dash", "-seg_duration", "1", "-use_template", "1", "-use_timeline", timeline,
           "-init_seg_name", "init-$RepresentationID$.m4s",
           "-media_seg_name", "chunk-$RepresentationID$-$Number%05d$.m4s", os.path.join(d, "manifest.mpd"))
    # a single-file track (SegmentBase) and a SegmentList with byte ranges, from one fragmented mp4
    one = os.path.join(root, "dash_single")
    os.makedirs(one)
    ff(*src, "-map", "0:v", "-map", "1:a", "-c:v", "libx264", "-preset", "ultrafast", "-g", "25", "-keyint_min", "25", "-sc_threshold", "0", "-c:a", "aac",
       "-movflags", "frag_keyframe+empty_moov+default_base_moof", os.path.join(one, "movie.mp4"))
    size = os.path.getsize(os.path.join(one, "movie.mp4"))
    open(os.path.join(one, "single.mpd"), "w").write(f'''<?xml version="1.0"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static" mediaPresentationDuration="PT4S">
 <Period><AdaptationSet mimeType="video/mp4">
  <Representation id="v" bandwidth="500000" width="320" height="240">
   <BaseURL>movie.mp4</BaseURL><SegmentBase indexRange="0-100"/>
  </Representation></AdaptationSet></Period></MPD>''')
    half = size // 2
    open(os.path.join(one, "list.mpd"), "w").write(f'''<?xml version="1.0"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static" mediaPresentationDuration="PT4S">
 <Period><AdaptationSet mimeType="video/mp4">
  <Representation id="v" bandwidth="500000" width="320" height="240">
   <SegmentList timescale="1" duration="2">
    <SegmentURL media="movie.mp4" mediaRange="0-{half - 1}"/>
    <SegmentURL media="movie.mp4" mediaRange="{half}-{size - 1}"/>
   </SegmentList></Representation></AdaptationSet></Period></MPD>''')


def build_dash_refusals(root):
    """Manifests Cleave must refuse (no ffmpeg needed)."""
    head = '<?xml version="1.0"?><MPD xmlns="urn:mpeg:dash:schema:mpd:2011" '
    open(os.path.join(root, "live.mpd"), "w").write(head + 'type="dynamic"><Period/></MPD>')
    open(os.path.join(root, "drm.mpd"), "w").write(head + '''type="static" mediaPresentationDuration="PT4S">
 <Period><AdaptationSet mimeType="video/mp4">
  <ContentProtection schemeIdUri="urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed"/>
  <Representation id="v" bandwidth="1" height="240"><BaseURL>x.mp4</BaseURL></Representation>
 </AdaptationSet></Period></MPD>''')

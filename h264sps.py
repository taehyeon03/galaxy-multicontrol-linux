"""H.264 SPS fix-up for low decode latency.

Hardware decoders (Qualcomm on the Galaxy Tab among them) hold back up to a whole
DPB of frames before output unless the SPS says no reordering happens. The encoder
sends no B-frames, so the SPS can say so: this adds (or completes) the VUI
bitstream_restriction with max_num_reorder_frames = 0 and max_dec_frame_buffering =
max_num_ref_frames, the same fix-up game-streaming servers do.
"""

HIGH_PROFILES = {100, 110, 122, 244, 44, 83, 86, 118, 128, 138, 139, 134, 135}


class BitReader:
    def __init__(self, data):
        self.data, self.pos = data, 0

    def u(self, n):
        v = 0
        for _ in range(n):
            byte = self.data[self.pos >> 3]
            v = (v << 1) | ((byte >> (7 - (self.pos & 7))) & 1)
            self.pos += 1
        return v

    def ue(self):
        zeros = 0
        while self.u(1) == 0:
            zeros += 1
            if zeros > 31:
                raise ValueError("bad exp-golomb")
        return (1 << zeros) - 1 + self.u(zeros)

    def se(self):
        k = self.ue()
        return (k + 1) // 2 if k & 1 else -(k // 2)


class BitWriter:
    def __init__(self):
        self.bits = []

    def u(self, n, v):
        self.bits.extend((v >> (n - 1 - i)) & 1 for i in range(n))

    def ue(self, v):
        v += 1
        n = v.bit_length()
        self.u(n - 1, 0)
        self.u(n, v)

    def copy(self, reader, start, end):
        """Copy bits [start, end) of reader's data verbatim."""
        r = BitReader(reader.data)
        r.pos = start
        self.bits.extend(r.u(1) for _ in range(end - start))

    def trailing(self):
        self.bits.append(1)
        while len(self.bits) % 8:
            self.bits.append(0)

    def bytes(self):
        out = bytearray()
        for i in range(0, len(self.bits), 8):
            b = 0
            for bit in self.bits[i:i + 8]:
                b = (b << 1) | bit
            out.append(b)
        return bytes(out)


def unescape(nal):
    """Remove emulation prevention bytes (00 00 03 -> 00 00)."""
    out, zeros = bytearray(), 0
    for b in nal:
        if zeros >= 2 and b == 3:
            zeros = 0
            continue
        out.append(b)
        zeros = zeros + 1 if b == 0 else 0
    return bytes(out)


def escape(rbsp):
    out, zeros = bytearray(), 0
    for b in rbsp:
        if zeros >= 2 and b <= 3:
            out.append(3)
            zeros = 0
        out.append(b)
        zeros = zeros + 1 if b == 0 else 0
    return bytes(out)


def _scaling_list(r, size):
    last = nxt = 8
    for _ in range(size):
        if nxt:
            nxt = (last + r.se() + 256) % 256
        last = nxt or last


def _hrd(r):
    cnt = r.ue() + 1
    r.u(4)
    r.u(4)
    for _ in range(cnt):
        r.ue()
        r.ue()
        r.u(1)
    r.u(20)


def fix_sps(nal):
    """SPS NAL unit (header byte included, no start code) -> fixed NAL unit.
    Returns the input unchanged if it can't be parsed."""
    try:
        return _fix(nal)
    except (IndexError, ValueError):
        return nal


def _fix(nal):
    rbsp = unescape(nal[1:])
    r = BitReader(rbsp)
    profile = r.u(8)
    r.u(16)                                   # constraint flags, level
    r.ue()                                    # seq_parameter_set_id
    if profile in HIGH_PROFILES:
        chroma = r.ue()
        if chroma == 3:
            r.u(1)
        r.ue()
        r.ue()
        r.u(1)
        if r.u(1):                            # seq_scaling_matrix_present_flag
            for i in range(8 if chroma != 3 else 12):
                if r.u(1):
                    _scaling_list(r, 16 if i < 6 else 64)
    r.ue()                                    # log2_max_frame_num_minus4
    poc = r.ue()
    if poc == 0:
        r.ue()
    elif poc == 1:
        r.u(1)
        r.se()
        r.se()
        for _ in range(r.ue()):
            r.se()
    refs = r.ue()                             # max_num_ref_frames
    r.u(1)
    r.ue()
    r.ue()
    if not r.u(1):                            # frame_mbs_only_flag
        r.u(1)
    r.u(1)
    if r.u(1):                                # frame_cropping_flag
        for _ in range(4):
            r.ue()
    vui_flag_pos = r.pos
    w = BitWriter()
    w.copy(r, 0, vui_flag_pos)
    w.u(1, 1)                                 # vui_parameters_present_flag
    if r.u(1):                                # existing VUI: keep everything before the restriction
        start = r.pos
        if r.u(1):
            if r.u(8) == 255:
                r.u(32)
        if r.u(1):
            r.u(1)
        if r.u(1):
            r.u(4)
            if r.u(1):
                r.u(24)
        if r.u(1):
            r.ue()
            r.ue()
        if r.u(1):
            r.u(32)
            r.u(32)
            r.u(1)
        nal_hrd = r.u(1)
        if nal_hrd:
            _hrd(r)
        vcl_hrd = r.u(1)
        if vcl_hrd:
            _hrd(r)
        if nal_hrd or vcl_hrd:
            r.u(1)
        r.u(1)                                # pic_struct_present_flag
        w.copy(r, start, r.pos)
    else:
        w.u(5, 0)                             # no aspect/overscan/signal/chroma-loc/timing info
        w.u(3, 0)                             # no NAL/VCL HRD, no pic_struct
    w.u(1, 1)                                 # bitstream_restriction_flag
    w.u(1, 1)                                 # motion_vectors_over_pic_boundaries_flag
    w.ue(2)                                   # max_bytes_per_pic_denom
    w.ue(1)                                   # max_bits_per_mb_denom
    w.ue(16)                                  # log2_max_mv_length_horizontal
    w.ue(16)                                  # log2_max_mv_length_vertical
    w.ue(0)                                   # max_num_reorder_frames
    w.ue(max(1, refs))                        # max_dec_frame_buffering
    w.trailing()
    return nal[:1] + escape(w.bytes())


def fix_access_unit(data, cache):
    """Annex B access unit: replace every SPS (NAL type 7) with its fixed version.
    cache maps original SPS bytes -> fixed bytes."""
    if all(b"\x00\x00\x01" + bytes([h]) not in data for h in (0x67, 0x47, 0x27, 0x07)):
        return data
    out = bytearray()
    starts = []
    i = 0
    while True:
        j = data.find(b"\x00\x00\x01", i)
        if j < 0:
            break
        starts.append(j + 3)
        i = j + 3
    if not starts:
        return data
    out += data[:starts[0]]
    for k, s in enumerate(starts):
        e = starts[k + 1] - 3 if k + 1 < len(starts) else len(data)
        nal = data[s:e]
        trail = b""
        if k + 1 < len(starts) and nal.endswith(b"\x00"):     # 4-byte start code of the next NAL
            nal, trail = nal[:-1], b"\x00"
        if nal and nal[0] & 0x1F == 7:
            fixed = cache.get(nal)
            if fixed is None:
                fixed = cache[nal] = fix_sps(nal)
            nal = fixed
        out += nal + trail
        if k + 1 < len(starts):
            out += b"\x00\x00\x01"
    return bytes(out)

"""
Read-only register dump of the NKT SuperK CHROMATUNE, to find registers (e.g. the
minimum output power NKT CONTROL shows for the current wavelength and linewidth).

It only READS: nothing is written, emission and the shutter are not touched.
Close NKT CONTROL's Ethernet link and QT3 Microscope's SuperK link first (one client
at a time).

    python -m qt3utils.tools.superk_register_dump
    python -m qt3utils.tools.superk_register_dump --host-ip 3.3.44.51

Prints every register 0x30-0x9F of the filter module (0x07) and the main module
(0x0F) that answers, as U8/U16/U32 and, for U32, also as mW (nW / 1e6). Saves the
same text to superk_registers_<time>.txt in the current folder.
"""

import argparse
import time

MODULES = {"filter (0x07)": 0x07, "main (0x0F)": 0x0F}
PORT_NAME = "qt3_superk_dump"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host-ip", default="3.3.44.51", help="this PC on the laser network (VQLM .51, TQLM .52)")
    ap.add_argument("--laser-ip", default="3.3.44.56")
    ap.add_argument("--port", type=int, default=10001)
    ap.add_argument("--first", type=lambda x: int(x, 0), default=0x30)
    ap.add_argument("--last", type=lambda x: int(x, 0), default=0x9F)
    args = ap.parse_args()

    import nkt_tools.NKTP_DLL as nkt

    lines = []

    def out(text):
        print(text)
        lines.append(text)

    pd = nkt.pointToPointPortData(args.host_ip, args.port, args.laser_ip, args.port, 0, 100)
    res = nkt.pointToPointPortAdd(PORT_NAME, pd)
    if res != 0:
        raise SystemExit(f"Could not set up the port: {nkt.P2PPortResultTypes(res)}")
    try:
        res = nkt.openPorts(PORT_NAME, autoMode=1, liveMode=1)
        if res != 0:
            raise SystemExit(f"Could not open the laser link: {nkt.PortResultTypes(res)}. "
                             "Close NKT CONTROL's Ethernet link and QT3 Microscope's SuperK link first.")
        try:
            time.sleep(0.3)
            out(f"SuperK register dump {time.strftime('%Y-%m-%d %H:%M:%S')} (read only)")
            for name, mod in MODULES.items():
                out(f"\n== {name} ==")
                out("reg    U8     U16      U32          U32 as mW")
                for reg in range(args.first, args.last + 1):
                    r8, v8 = nkt.registerReadU8(PORT_NAME, mod, reg, -1)
                    if r8 != 0:
                        continue
                    r16, v16 = nkt.registerReadU16(PORT_NAME, mod, reg, -1)
                    r32, v32 = nkt.registerReadU32(PORT_NAME, mod, reg, -1)
                    s16 = f"{v16:<8}" if r16 == 0 else "-       "
                    s32 = f"{v32:<12} {v32 / 1e6:.6g}" if r32 == 0 else "-"
                    out(f"0x{reg:02X}   {v8:<6} {s16} {s32}")
                    # Multi-value registers (like 0x32 = center, bandwidth, power): read at byte offsets too.
                    for idx in (2, 4, 6, 8):
                        r, v = nkt.registerReadU32(PORT_NAME, mod, reg, idx)
                        r2, w = nkt.registerReadU16(PORT_NAME, mod, reg, idx)
                        if r == 0 or r2 == 0:
                            out(f"   [{idx}] U16 {w if r2 == 0 else '-':<8} U32 {v if r == 0 else '-'}"
                                + (f"  ({v / 1e6:.6g} mW)" if r == 0 else ""))
        finally:
            nkt.closePorts(PORT_NAME)
    finally:
        nkt.pointToPointPortDel(PORT_NAME)

    fname = f"superk_registers_{time.strftime('%Y%m%d_%H%M%S')}.txt"
    with open(fname, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    print(f"\nSaved {fname}. Emission and the shutter were not touched.")


if __name__ == "__main__":
    main()

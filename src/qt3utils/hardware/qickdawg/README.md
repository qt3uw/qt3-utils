# QICK-DAWG on the VQLM

The VQLM laser gate is a PMOD pin on a QICK-DAWG board (sandialabs/qick-dawg on an
RFSoC running PYNQ). The lab PC talks to the board over Pyro4:

* on the board, a **Pyro4 name server** (port 8888) and a **QICK daemon** that loads the
  firmware and registers the `QickSoc` as `myqick`;
* on the PC, `qickdawg.start_client('<board ip>')`, then e.g. `qickdawg.laser_on(cfg)`.

Upstream runs the two board pieces from `run_server/name_server.ipynb` and
`run_server/qick_daemon.ipynb`.

## Why it drops after a few days

1. **The servers live in Jupyter kernels.** If the board reboots, loses power, or Jupyter
   restarts, nothing starts them again. You have to open both notebooks by hand.
2. **The server runs out of connection threads.** Pyro4's server keeps one thread per
   client connection, 40 at most. Every notebook kernel or app that connected and then
   crashed, was restarted, went to sleep, or lost the link keeps its thread. Linux only
   notices a dead peer after more than 2 hours, if ever. Once 40 have piled up, every new
   connection is refused with `no free workers, increase server threadpool size`.
   This was reproduced with the notebook's exact settings.
3. **Clients never reconnect.** After any network blip, a notebook's `qd.soc` proxy is dead
   and stays dead until the notebook is re-run.
4. **The PC side of the link.** The board used to be reached over its USB cable
   (192.168.3.1 is PYNQ's USB-network address). Windows drops that USB network link when the
   board reboots, and on Oct 26 2026 it hung a PC restart (bugcheck 0x9F in usbrndis6). Since
   2026-11-12 the board is on Ethernet instead, through a USB-Ethernet adapter on the PC, and
   its USB cable is unplugged.

## Fix

| Piece | What it does |
|---|---|
| `board/qick_server.py` | One script that runs the name server and the QICK daemon. `--install` makes it a systemd service, so it starts at boot and restarts within 10 s if it crashes. The thread pool is 200, and TCP keepalive drops dead clients after about 2 min. A watchdog restarts everything if the board stops answering for 90 s. Same port and name as the notebooks, so `qd.start_client(...)` works unchanged. |
| `client.py` | `QickDawgClient`: connects like `start_client`, reconnects and retries once if a call fails, and has a 10 s timeout instead of hanging. Also a command-line check. |
| `applications/qt3laser` | Small laser ON/OFF window, also launched from qdlhome. It checks the board every 30 s, reconnects by itself, and shows "unknown" if the board server restarted, because a restart can reset the pin. |

## Bring-up (one time)

All `ssh`/`scp` commands run from the VQLM PC (PowerShell). Replace `192.168.2.99` if your
board has a different address. The board's default password is `xilinx`.

1. Find the firmware path your `qick_daemon.ipynb` uses (its `qick_path = ...` line). Check it exists:

       ssh xilinx@192.168.2.99 "ls /home/xilinx/jupyter_notebooks/qick-dawg/firmware/photon_counting/"

2. Stop the notebooks: in the board's Jupyter page, *Running* tab, shut down the
   `name_server` and `qick_daemon` kernels.

3. Copy the script and install the service (use your bitfile path):

       scp src\qt3utils\hardware\qickdawg\board\qick_server.py xilinx@192.168.2.99:/home/xilinx/
       ssh -t xilinx@192.168.2.99 "sudo python3 /home/xilinx/qick_server.py --install --host 192.168.2.99 --bitfile /home/xilinx/jupyter_notebooks/qick-dawg/firmware/photon_counting/qick_4x2.bit"

   Watch it start (Ctrl+C to stop watching):

       ssh -t xilinx@192.168.2.99 "sudo journalctl -u qick-server -f"

4. The PC reaches the board over a private Ethernet link: a USB-Ethernet adapter on the PC
   (Realtek USB, fixed address 192.168.2.1/24, no gateway) cabled straight to the board's
   Ethernet port. The board answers at 192.168.2.99, PYNQ's built-in fixed Ethernet address, so
   nothing changes on the board. In admin PowerShell (use your adapter's name from `Get-NetAdapter`):

       New-NetIPAddress -InterfaceAlias "Ethernet 3" -IPAddress 192.168.2.1 -PrefixLength 24

   Keep the board's USB cable unplugged.

5. Test from the PC:

       python -m qt3utils.hardware.qickdawg.client --host 192.168.2.99
       python -m qt3utils.hardware.qickdawg.client --host 192.168.2.99 --laser on
       python -m qt3utils.hardware.qickdawg.client --host 192.168.2.99 --laser off

6. Reboot test: `ssh -t xilinx@192.168.2.99 "sudo reboot"`, wait about 5 minutes (the board waits for DHCP, then
   2 minutes more before loading QICK), and run
   step 5 again without touching any notebook.

Undo at any time with
`ssh -t xilinx@192.168.2.99 "sudo python3 /home/xilinx/qick_server/qick_server.py --uninstall"`,
then use the notebooks as before.

## If it still drops

Run `python -m qt3utils.hardware.qickdawg.client --host 192.168.2.99` when it happens. The
first failing step tells you where the problem is:

* **1 fails (port closed):** the board is off, the link is down, or the service died. Run
  `ping 192.168.2.99`, then `sudo journalctl -u qick-server -n 100` on the board.
* **2 or 3 fails:** the service is up but QICK isn't answering. The journal shows why, and
  the watchdog will restart it within about 2 minutes.

## Laser state (added 2026-12-08)

The laser pin can't be read back, so the board server works it out instead. Every
QICK program (laser on/off, PL intensity, ODMR, any notebook sequence) is loaded through
`load_bin_program`. The server reads the program's last write to the laser pin and
records where it leaves the pin, with the time and the client's address. A service start
reloads the firmware, which sets the pin low, so that is recorded as OFF. The record is in
`/home/xilinx/qick_server/laser_state.json` on the board, and each change is logged:

    ssh -t xilinx@192.168.2.99 "sudo journalctl -u qick-server | grep 'Laser pin'"

QT3 Microscope's laser panel shows that state instead of "?" and picks up changes made by
notebooks within 30 s. The details (since when, set by what) are in the unfolded panel.
Check from the PC with `python -m qt3utils.hardware.qickdawg.client --state`.


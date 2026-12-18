# One model, two phones: Android hosts, iPhone computes

Two-device mode runs the split with no laptop. The Android phone does what the laptop did. It runs
the coordinator, holds the model file, runs `sc-split-probe` and runs its own `sc-rpc-worker`. The
iPhone runs the unchanged **ShareCompute Worker** app as the only remote worker.

**Status: loopback only.** Two workers on one Linux machine pass with tokens equal to the pinned
Coder 1.5B reference. A coordinator-mode run with a Linux stand-in for the iPhone reaches the
two-device gate and is correctly refused. Nothing has run in Termux or on the phones yet.

## Why the Android phone hosts

The host must start child processes (the probe and its own worker), run Python and keep a TLS
server listening. iOS allows an app none of these, so the iPhone 16e stays a worker even though its
A18 is the faster CPU. Termux on Android allows all three.

## Layout and budgets

| Order | Node | Runs | Default budget |
|---|---|---|---|
| RPC0 | `android` | coordinator, probe, local worker (in Termux) | 2,048 MiB |
| RPC1 | `iphone` | ShareCompute Worker app | 1,536 MiB |

The iPhone holds the last layers and the output layer. Layers are shared in proportion to the
budgets. Change them with `init --budgets ANDROID IPHONE`.

The Android phone carries more than its worker budget: it also runs the probe and the coordinator.
Until a run records its free memory, start with the `coder` (Coder 1.5B Q8_0, 1.8 GB) or
`qwen3b-q4` profile. Leave the 3B Q8_0 capacity model (3.4 GB file, about 3,209 MiB pooled in F43)
until then. Its arithmetic fits the two default budgets (3,584 MiB) with about 375 MiB to spare,
which is less than the laptop's share was in F43.

## Prepare the Android phone (Termux)

Close the ShareCompute Android app first. Its worker would hold memory on the same phone.

```sh
pkg install python python-cryptography git clang cmake ninja
pip install qrcode           # optional: shows the iPhone's pairing as a QR code in the terminal
git clone https://github.com/joeydd032995-pixel/ShareCompute.git
cd ShareCompute
python scripts/build_split_runtime.py --platform android --jobs 4
python scripts/download_split_model.py --profile coder
termux-wake-lock             # keep Android from suspending Termux during the run
```

The build makes both `build/android/bin/sc-rpc-worker` and `build/android/bin/sc-split-probe`. The
model goes to `models/split-coder.gguf`.

## Easiest: the dashboard

On the Android phone, from the repository folder in Termux:

```sh
python scripts/split_launcher.py
```

Under Android it starts in two-phone mode by itself (`--devices two` forces it). Open the printed
`http://127.0.0.1:…` address in the phone's browser; Termux's `termux-open-url` is used when it is
installed. Check **This phone's Wi-Fi address**, pick a model and press **Start test**. The launcher
downloads the model once, pairs the iPhone into its own `pairing-two` folder, and shows one QR code.
In the iPhone app, tap **Scan laptop QR** and scan the Android screen. The result and **Download all
logs** appear on the same page. It uses the binaries in `build/android/bin` unless `--bin-dir` says
otherwise.

The manual commands below do the same without the dashboard.

## Pair

Find the phone's Wi-Fi IPv4 address (`ip -4 addr show wlan0`). The iPhone must be on the same
Wi-Fi. A hotspot from the Android phone also works in principle.

```sh
python scripts/split_cluster.py init --devices two --host 192.168.1.23 --dir .sc-pairing
python scripts/split_cluster.py code --dir .sc-pairing --node iphone
```

`code` prints the iPhone's `sc1.` pairing code, and a QR code if `qrcode` is installed. Scan it in
**ShareCompute Worker**, or paste the code under **Paste code or import file**. If the Wi-Fi address
has changed since `init`, run `code --host NEW_ADDRESS` to update every pairing file.

## Run

```sh
python scripts/split_cluster.py coordinator --config .sc-pairing/cluster.json \
  --worker-binary build/android/bin/sc-rpc-worker --probe-binary build/android/bin/sc-split-probe \
  --model models/split-coder.gguf --reference native/split/reference-coder.json \
  --tokens 16 --join-timeout 600 --out split-runs/two-phone-1
```

Then tap **Connect** on the iPhone and keep the app in the foreground until the result prints.
Use a new `--out` directory for each run.

## What a PASS means

`report.json` reads `"devices": "two"` and passes only when:

- The tokens equal the pinned reference.
- Both nodes have nonempty, disjoint layers, positive graph counts, allocations and traffic both ways.
- All components name one build commit.
- `android` reports platform `android` (Termux sets `ANDROID_ROOT`) and `iphone` reports `ios`.
  Neither is a simulator.
- The iPhone is on a non-loopback address.

The Android worker reaches the relay over loopback by design, because it is the host. That is the
one difference from the three-device gate. Platform flags are what the workers report, not
hardware attestation.

## Not yet established

- Whether Termux builds and runs the probe on the moto g 5G 2024, and how much free memory the
  phone has during a run.
- Speed. Loopback timings in a container say nothing about the phones.
- Whether a QR code drawn in a terminal scans reliably. Pasting the code is the fallback.
- The dashboard on a phone's browser was checked only in desktop Chromium at phone width, driven against a Linux stand-in for the iPhone.
- The coordinator's messages still say "laptop" in places (stall and heartbeat diagnostics). In
  two-device mode, read it as "the host phone".

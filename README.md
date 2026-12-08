# Smart LAN Security Camera (V7.4)

A lightweight, self-hosted local network security camera system that repurposes spare **Android** and **KaiOS (JioPhone)** devices into motion-activated IP cameras with live audio, smart night vision, and organized MP4 archiving. A single Python Flask-SocketIO server manages dual HTTP/HTTPS connections simultaneously, encodes recordings asynchronously via FFmpeg, and serves a responsive command console directly in any modern browser.

---

## Core Architecture & Capabilities

The system splits responsibilities cleanly across three files so older feature phones stay responsive while modern smartphones take full advantage of hardware camera controls.

| Component | Key Responsibilities |
| :--- | :--- |
| **`server.py`** | Runs parallel HTTP (`:8000`) and HTTPS (`:8443`) listeners, authenticates viewers with constant-time password checks and per-IP brute-force lockout, runs closed-loop exposure control with YCbCr luminance-only WDR shadow lift and corrupted-frame filtering, encodes clips asynchronously via a background FFmpeg queue, generates cached JPEG thumbnails, and exposes paginated search/playback/delete APIs. |
| **`templates/phone_camera.html`** | Universal camera transmitter supporting both modern Android Chrome (HTTPS Secure Contexts, `exposureMode: "continuous"` hardware EV, Screen Wake Lock, lens flipping) and legacy KaiOS Gecko 48 (HTTP LAN streaming, native Ogg/Opus audio, canvas fallback). Features adaptive three-tier battery power profiles, stealth blackout mode, and self-healing camera and socket watchdogs. |
| **`templates/viewer.html`** | Password-protected command console featuring an auto-fitting, rotation-aware live monitor (which bakes rotation into snapshots and local WebM recordings), split live-speaker and local-recording audio pipelines supporting both Android WebM/Opus and KaiOS Ogg/Opus, camera tuning sliders, an isolated-scroll date folder sidebar, and a popup Recordings Explorer with folder/date/time search, thumbnail previews, inline playback, and paginated infinite scroll. |

---

## Project Structure

Place the HTML templates inside a `templates/` directory next to `server.py`. Runtime directories (`recordings/`, `temp_motion/`, and `certs/`) are created automatically on first launch and excluded from Git.

```text
.
├── server.py
├── requirements.txt
├── README.md
└── templates/
    ├── viewer.html
    └── phone_camera.html
```

Saved footage is automatically organized into daily subfolders with start-to-end timestamps and cached thumbnails:

```text
recordings/
└── 2026-12-08/
    ├── .thumbs/
    │   └── rec_22-13-04_to_22-14-19.mp4.jpg
    ├── rec_22-13-04_to_22-14-19.mp4
    └── rec_23-59-50_to_2026-12-09_00-00-18.mp4
```

---

## Prerequisites & Installation

You need **Python 3.9+** and **FFmpeg** installed and accessible in your system `PATH`. On Windows, FFmpeg can be installed via `winget install Gyan.FFmpeg`; on Debian/Ubuntu/Raspberry Pi OS, run `sudo apt update && sudo apt install ffmpeg`; on macOS, run `brew install ffmpeg`.

Clone the repository, set up a virtual environment, and install the Python dependencies:

```bash
git clone https://github.com/surya-quanta/phone-securitycamera-system.git
#Alternatively, you can download the downloadable zip file directly and cd into the directory wherever kept
cd phone-securitycamera-system

python -m venv venv
# Windows:
venv\Scripts\activate
# Linux / macOS:
source venv/bin/activate

pip install -r requirements.txt
```

---

## Configuration

For security, set your viewer password through environment variables before launching the server rather than leaving the default password in place. Additional behavior tuning constants (`RECORD_TIMEOUT`, `MAX_CLIP_DURATION`, `AUDIO_BOOST`, and `MIN_FREE_DISK_MB`) can be adjusted near the top of `server.py`.

| Environment Variable | Default Value | Description |
| :--- | :--- | :--- |
| `CAM_VIEWER_PASSWORD` | `pass` | Password required to unlock the viewer dashboard and issue HTTP API session tokens. |
| `CAM_SECRET_KEY` | Random 32-byte hex | Flask session secret key; regenerated automatically on startup if unset. |
| `CAM_PORT` | `8000` | Primary HTTP port for PC viewers and KaiOS camera nodes. |
| `CAM_HTTPS_PORT` | `8443` | Parallel HTTPS port automatically enabled for modern Android camera nodes. |

#Also download and and add the ffmpeg/bin location to path variables in Windows.
#ffmpeg is usually already available by default on Linux
Launch the server on your LAN:

```bash
# Linux / macOS
export CAM_VIEWER_PASSWORD="your-strong-password"
python server.py

# Windows PowerShell
$env:CAM_VIEWER_PASSWORD="your-strong-password"
python server.py
```

On startup, the terminal prints your machine's detected LAN IP along with ready-to-open URLs for HTTP viewers, KaiOS cameras, and Android HTTPS cameras.

---

## Connecting Devices

Ensure your host computer, camera phone, and viewing device are connected to the same local Wi-Fi network and that your host firewall allows inbound TCP traffic on ports `8000` and `8443`.

| Device Role | URL to Open | Notes |
| :--- | :--- | :--- |
| **Viewer Console (PC / Mobile)** | `http://<SERVER_IP>:8000/` or `https://<SERVER_IP>:8443/` | Enter your configured viewer password to unlock live view, audio, camera controls, and the Recordings Explorer. |
| **KaiOS / JioPhone Camera** | `http://<SERVER_IP>:8000/phone` | Runs directly over HTTP with no certificate prompt, native Ogg/Opus audio, and server-offloaded YCbCr night vision. |
| **Modern Android Camera** | `https://<SERVER_IP>:8443/phone` | Modern Android browsers require HTTPS for camera permissions and Screen Wake Lock. On first visit, tap **Advanced** and proceed past the self-signed local certificate warning once. Opening the HTTP URL on Android automatically displays a one-tap **Switch to Secure HTTPS** button. |

---

## HTTP API Reference

All recordings endpoints require a valid session token issued during Socket.IO authentication, passed either via the `X-Auth-Token` header or the `?token=` query parameter.

| Method & Endpoint | Description |
| :--- | :--- |
| `GET /api/health` | Public health check returning server version, active HTTPS port, and whether Pillow YCbCr WDR is enabled. |
| `GET /api/recordings/folders` | Returns lightweight date-folder summaries (clip count, total MB, earliest/latest clip times) and disk storage statistics. |
| `GET /api/recordings/search` | Paginated clip search supporting `folder`, `date_from`, `date_to`, `time_from`, `time_to`, `q`, `page`, and `per_page` (10–100, default 60). |
| `GET /api/recordings/<date>/<file>` | Streams the requested MP4 with HTTP Range seeking support; append `?download=1` to force file download. |
| `GET /api/recordings/<date>/<file>/thumb` | Serves the cached JPEG thumbnail (generating one via FFmpeg automatically for legacy clips if missing). |
| `DELETE /api/recordings/<date>/<file>` | Deletes both the MP4 recording and its thumbnail, pruning empty date folders automatically. |

---

## Troubleshooting

| Symptom | Likely Cause & Resolution |
| :--- | :--- |
| **Android does not ask for camera permission** | You opened the plain `http://` LAN URL. Switch to `https://<SERVER_IP>:8443/phone` and accept the local certificate once, or verify `cryptography` (or system `openssl`) is installed so port `8443` starts. |
| **Recordings are not saving as MP4** | `ffmpeg` is missing from your system `PATH`. Confirm `ffmpeg -version` runs in the same terminal before starting `server.py`. |
| **Dark rooms look dim or noisy on KaiOS** | Verify the server startup banner prints `Server WDR + AntiGlitch : ENABLED (Pillow)`. If it shows client fallback, run `pip install Pillow` and restart. |
| **Phone disconnects when screen sleeps** | Tap the camera screen once to activate Screen Wake Lock, keep the phone browser in the foreground, and use the built-in **Blackout** button to minimize display battery drain while keeping the sensor active. |
| **Cannot connect from phone over Wi-Fi (especially on Windows)** | Check Windows Defender Firewall or `ufw` on the server host to permit inbound TCP ports `8000` and `8443`, and disable AP/client isolation on your router if enabled. |

---

## Security & Future Expansion

This server is designed for private local networks and uses a self-signed development certificate for LAN HTTPS. If you ever expose the dashboard beyond your home Wi-Fi, place it behind a hardened VPN such as Tailscale or WireGuard, or terminate TLS through a reverse proxy like Caddy or Nginx with a trusted certificate. The modular architecture also leaves plenty of room for future extensions such as Telegram or webhook motion notifications, multi-camera room tabs, optional `python-dotenv` configuration loading, or lightweight person detection on incoming frames.

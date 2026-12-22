"""
Web dashboard (Flask) for modalix_batch_upgrade.py.

Started by the manager with --mode web or --mode both. It reads the manager's live state
and lets you watch every process (TFTP server and each board's flash) and type into it.
"""

import base64
import logging
import os
import threading
import time

from flask import Flask, abort, jsonify, request, send_from_directory

WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")


def create_app(mgr):
    app = Flask(__name__, static_folder=None)
    Job = mgr.job_class

    @app.get("/")
    def index():
        return send_from_directory(WEB_DIR, "index.html")

    @app.get("/assets/<path:name>")
    def assets(name):
        return send_from_directory(WEB_DIR, name)

    @app.get("/api/state")
    def state():
        return jsonify(mgr.snapshot(request.args.get("since", 0, type=int)))

    @app.get("/api/jobs/<int:job_id>/output")
    def job_output(job_id):
        job = mgr.get_job(job_id)
        if job is None:
            abort(404)
        start, lines, partial, total = job.buf.since(request.args.get("since", 0, type=int))
        return jsonify({"job": mgr.job_info(job), "start": start, "lines": lines,
                        "partial": partial, "total": total})

    @app.post("/api/stream")
    def stream():
        """Long poll for all open web terminals at once: {"jobs": {id: [offset, running]}} -> new raw output."""
        want = (request.get_json(silent=True) or {}).get("jobs") or {}
        try:
            want = {int(k): (int(v[0]), bool(v[1])) for k, v in want.items()}
        except (TypeError, ValueError, IndexError, AttributeError):
            abort(400)

        def collect():
            out = {}
            for jid, (offset, running) in want.items():
                job = mgr.get_job(jid)
                if job is None:
                    out[jid] = {"gone": True}
                    continue
                data, nxt = job.raw_since(offset)
                if data or job.running != running:
                    out[jid] = {"data": base64.b64encode(data).decode(), "next": nxt, "job": mgr.job_info(job)}
            return out

        end = time.monotonic() + 5
        with Job.activity:
            while not (out := collect()):
                left = end - time.monotonic()
                if left <= 0 or not Job.activity.wait(left):
                    break
        return jsonify(out)

    @app.post("/api/jobs/<int:job_id>/keys")
    def job_keys(job_id):
        """Raw keystrokes from a web terminal."""
        job = mgr.get_job(job_id)
        if job is None:
            abort(404)
        if not job.running:
            return jsonify({"ok": False, "error": "process has exited"}), 409
        data = request.get_data()[:65536]
        if not getattr(job, "ssh_key", None):        # never let a stray Ctrl+C kill a flash or the TFTP server
            data = data.translate(None, b"\x03\x04\x1a\x1c")
        job.send(data)
        return jsonify({"ok": True})

    @app.post("/api/jobs/<int:job_id>/size")
    def job_size(job_id):
        job, data = mgr.get_job(job_id), request.get_json(silent=True) or {}
        if job is None:
            abort(404)
        if getattr(job, "ssh_key", None):            # the other processes keep the size they were started with
            try:
                job.set_size(min(int(data["rows"]), 300), min(int(data["cols"]), 500))
            except (KeyError, TypeError, ValueError):
                abort(400)
        return jsonify({"ok": True})

    @app.post("/api/jobs/<int:job_id>/input")
    def job_input(job_id):
        job = mgr.get_job(job_id)
        if job is None:
            abort(404)
        if not job.running:
            return jsonify({"ok": False, "error": "process has exited"}), 409
        data = request.get_json(silent=True) or {}
        keys = {"ctrl-c": b"\x03", "ctrl-d": b"\x04", "tab": b"\t"}
        if "key" in data:
            if data["key"] not in keys:
                return jsonify({"ok": False, "error": "unknown key"}), 400
            job.send(keys[data["key"]])
            return jsonify({"ok": True})
        text = str(data.get("text", ""))[:4096]
        payload = text.encode() + (b"\r" if data.get("enter", True) else b"")
        job.send(payload)
        if not getattr(job, "ssh_key", None):
            mgr.event(f"web: sent input to process '{job.name}'")
        return jsonify({"ok": True})

    @app.post("/api/cards/connect")
    def connect_card():
        data = request.get_json(silent=True) or {}
        job, msg = mgr.connect(str(data.get("key", "")), source="web")
        return jsonify({"ok": job is not None, "job": job, "error": msg or None}), (200 if job is not None else 409)

    @app.post("/api/devices/evict")
    def evict_device():
        data = request.get_json(silent=True) or {}
        ok, msg = mgr.evict(str(data.get("key", "")), force=bool(data.get("force")), source="web")
        return jsonify({"ok": ok, "error": None if ok else msg}), (200 if ok else 409)

    @app.post("/api/devices/retry")
    def retry_device():
        data = request.get_json(silent=True) or {}
        ok, msg = mgr.retry(str(data.get("key", "")), source="web")
        return jsonify({"ok": ok, "error": None if ok else msg}), (200 if ok else 409)

    @app.post("/api/devices/reflash")
    def reflash_device():
        data = request.get_json(silent=True) or {}
        ok, msg = mgr.reflash(str(data.get("key", "")), source="web")
        return jsonify({"ok": ok, "error": None if ok else msg}), (200 if ok else 409)

    @app.get("/api/completed")
    def completed():
        return jsonify({"rows": mgr.history.newest(), "today": mgr.history.today()})

    @app.get("/api/completed.csv")
    def completed_csv():
        import csv
        import io
        rows, out = mgr.history.newest()[::-1], io.StringIO()
        if rows:
            w = csv.DictWriter(out, list(rows[0]))
            w.writeheader()
            w.writerows(rows)
        return app.response_class(out.getvalue(), mimetype="text/csv",
                                  headers={"Content-Disposition": "attachment; filename=completed-boards.csv"})

    @app.get("/api/settings")
    def get_settings():
        return jsonify(mgr.settings())

    @app.post("/api/settings")
    def set_settings():
        data = request.get_json(silent=True) or {}
        errors = {}
        for key, value in data.items():
            ok, msg = mgr.update_setting(key, value, "web")
            if not ok:
                errors[key] = msg
        return jsonify({"ok": not errors, "errors": errors, "settings": mgr.settings()}), (200 if not errors else 400)

    @app.post("/api/restart")
    def restart_dashboard():
        ok, msg = mgr.request_restart("web")
        return jsonify({"ok": ok, "message": msg, "pending": mgr.restart_pending}), (200 if ok else 409)

    @app.post("/api/server/restart")
    def restart_server():
        mgr.start_server()
        return jsonify({"ok": True, "tftp": mgr.server_state()})

    return app


def _local_addrs():
    import re
    import subprocess
    out = subprocess.run(["ip", "-o", "-4", "addr"], capture_output=True, text=True).stdout
    return [a for a in re.findall(r"inet (\d+\.\d+\.\d+\.\d+)", out) if not a.startswith("127.")]


def self_signed_cert(mgr, folder):
    """Create (once) a self-signed certificate valid for localhost and every local IPv4 address.
    HTTPS makes the page a 'secure context', which browsers require for notifications."""
    import subprocess
    os.makedirs(folder, exist_ok=True)
    cert, key = os.path.join(folder, "web-cert.pem"), os.path.join(folder, "web-key.pem")
    addrs = _local_addrs()
    san = ",".join(["DNS:localhost", "IP:127.0.0.1"] + [f"IP:{a}" for a in addrs])
    stamp = os.path.join(folder, "web-cert.san")
    try:
        old = open(stamp).read()
    except OSError:
        old = None
    if old != san or not (os.path.exists(cert) and os.path.exists(key)):
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "3650",
                        "-subj", "/CN=ModaFleet", "-addext", f"subjectAltName={san}",
                        "-keyout", key, "-out", cert], check=True, capture_output=True)
        os.chmod(key, 0o600)
        with open(stamp, "w") as f:
            f.write(san)
        mgr.event(f"Created a self-signed HTTPS certificate ({cert}) - the browser will warn once; accept it")
    if os.environ.get("SUDO_UID"):
        for pth in (folder, cert, key, stamp):
            try:
                os.chown(pth, int(os.environ["SUDO_UID"]), int(os.environ["SUDO_GID"]))
            except (OSError, ValueError, KeyError):
                pass
    return cert, key


def start(mgr, host="0.0.0.0", port=8080, https=False, cert_dir=None):
    """Run the dashboard in a background thread; returns its URL. Raises if the port is busy."""
    from werkzeug.serving import make_server

    logging.getLogger("werkzeug").disabled = True     # keep request logs off the terminal UI
    ssl_ctx = None
    if https:
        import ssl
        cert, key = self_signed_cert(mgr, cert_dir or os.path.join(os.path.dirname(os.path.abspath(__file__)), ".cache"))
        ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ssl_ctx.load_cert_chain(cert, key)
    server = make_server(host, port, create_app(mgr), threaded=True, ssl_context=ssl_ctx)
    threading.Thread(target=server.serve_forever, daemon=True, name="web").start()
    scheme = "https" if https else "http"
    shown = "localhost" if host in ("127.0.0.1", "0.0.0.0", "") else host
    url = f"{scheme}://{shown}:{port}"
    if host in ("0.0.0.0", ""):
        addrs = _local_addrs()
        others = ", ".join(f"{scheme}://{a}:{port}" for a in addrs)
        mgr.event(f"Web dashboard on {url}" + (f" and {others}" if others else "")
                  + " - anyone who can reach it can type into the processes", "warn")
    else:
        mgr.event(f"Web dashboard on {url}")
    return url

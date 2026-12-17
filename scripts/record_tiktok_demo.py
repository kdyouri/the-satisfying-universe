"""Record the TikTok audit demo video from the live studio.

Phases:
  phase1    Autonomous studio pass: login, dashboard, confirmation screen, publish.
  phase2    Interactive TikTok pass: the owner signs in once, then the private
            post profile is shown.
  assemble  Concatenate the recorded webm clips into one MP4 under 50 MB.

Secrets come from the environment (STUDIO_TOKEN); nothing is printed.
"""

import argparse
import os
import subprocess
import sys
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

ORIGIN = os.environ.get("STUDIO_ORIGIN", "https://studio.technoinno.live")
HANDLE = os.environ.get("TIKTOK_HANDLE", "technoinno0")
OUTPUT = Path(os.environ.get("DEMO_DIR", "generated/tiktok-demo"))
VIEWPORT = {"width": 1280, "height": 800}


def wait_for_login(page, timeout_seconds=600):
    """Wait until the owner finished the TikTok sign-in inside the visible browser."""
    deadline = time.time() + timeout_seconds
    while time.time() < deadline:
        if "/login" not in page.url and page.url.startswith("https://www.tiktok.com"):
            return True
        time.sleep(2)
    return False


def phase1(job_id: str) -> Path:
    token = os.environ.get("STUDIO_TOKEN")
    if not token:
        sys.exit("STUDIO_TOKEN manquant dans l'environnement")
    OUTPUT.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=False, slow_mo=350)
        context = browser.new_context(
            viewport=VIEWPORT,
            record_video_dir=str(OUTPUT),
            record_video_size=VIEWPORT,
        )
        page = context.new_page()
        page.goto(ORIGIN + "/login", wait_until="networkidle")
        page.locator("input[name=csrf]").get_attribute("value")
        page.fill("input[name=password]", token)
        page.click("button[type=submit]")
        page.wait_for_url("**/admin")
        page.wait_for_timeout(2500)
        page.locator("text=TikTok · TechnoInno").first.scroll_into_view_if_needed()
        page.wait_for_timeout(4000)
        page.click(f"a[href='/tiktok/post/{job_id}']")
        page.wait_for_url("**/tiktok/post/**")
        page.wait_for_timeout(5000)
        page.select_option("select[name=privacy]", "SELF_ONLY")
        page.wait_for_timeout(2500)
        page.click("button[type=submit]")
        page.wait_for_url("**posted=1**", timeout=120000)
        page.wait_for_timeout(8000)
        video_path = Path(page.video.path())
        context.close()
        browser.close()
    clip = OUTPUT / "clip-studio.webm"
    video_path.replace(clip)
    return clip


def profile_logged_in(page) -> bool:
    """A signed-out visitor sees the sidebar 'Se connecter' button on profiles."""
    page.goto(f"https://www.tiktok.com/@{HANDLE}", wait_until="domcontentloaded")
    page.wait_for_timeout(4000)
    return page.locator("text=Se connecter").count() == 0


def phase2() -> Path:
    OUTPUT.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=False, slow_mo=350)
        context = browser.new_context(
            viewport=VIEWPORT,
            record_video_dir=str(OUTPUT),
            record_video_size=VIEWPORT,
        )
        page = context.new_page()
        deadline = time.time() + 600
        logged = False
        while time.time() < deadline and not logged:
            page.goto("https://www.tiktok.com/login/qr")
            print("Scannez le QR code avec l'application TikTok et confirmez la connexion.")
            while time.time() < deadline and "/login" in page.url:
                time.sleep(2)
            logged = profile_logged_in(page)
        if not logged:
            sys.exit("Connexion TikTok non détectée dans le délai imparti")
        page.wait_for_timeout(8000)
        page.mouse.wheel(0, 400)
        page.wait_for_timeout(6000)
        video_path = Path(page.video.path())
        context.close()
        browser.close()
    clip = OUTPUT / "clip-tiktok.webm"
    video_path.replace(clip)
    return clip


def wait_for_tiktok_session(page, deadline) -> bool:
    """Poll the main page; verify the session once per navigation away from /login."""
    logged = False
    while time.time() < deadline:
        time.sleep(3)
        if "/login" in page.url:
            continue
        # The main page left the login screen: verify the session once, then
        # return to the login page if the session is not established.
        logged = profile_logged_in(page)
        if logged:
            break
        page.goto("https://www.tiktok.com/login/login-or-signup/")
    return logged


def phase3() -> Path:
    """Google-SSO pass using the persisted Chrome for Testing profile."""
    OUTPUT.mkdir(parents=True, exist_ok=True)
    profile = Path.home() / "Library/Application Support/Google/Chrome for Testing"
    with sync_playwright() as playwright:
        context = playwright.chromium.launch_persistent_context(
            str(profile),
            headless=False,
            slow_mo=350,
            viewport=VIEWPORT,
            record_video_dir=str(OUTPUT),
            record_video_size=VIEWPORT,
        )
        page = context.pages[0] if context.pages else context.new_page()
        page.goto("https://www.tiktok.com/login/login-or-signup/")
        print("Cliquez « Continuer avec Google » puis choisissez le compte TechnoInno.")
        if not wait_for_tiktok_session(page, time.time() + 600):
            sys.exit("Connexion TikTok non détectée dans le délai imparti")
        page.goto(f"https://www.tiktok.com/@{HANDLE}")
        page.wait_for_timeout(8000)
        page.mouse.wheel(0, 400)
        page.wait_for_timeout(6000)
        video_path = Path(page.video.path())
        context.close()
    clip = OUTPUT / "clip-tiktok.webm"
    video_path.replace(clip)
    return clip


def phase4() -> Path:
    """Native TikTok email/password pass on the persisted profile (no Google)."""
    OUTPUT.mkdir(parents=True, exist_ok=True)
    profile = Path.home() / "Library/Application Support/Google/Chrome for Testing"
    with sync_playwright() as playwright:
        context = playwright.chromium.launch_persistent_context(
            str(profile),
            headless=False,
            slow_mo=350,
            viewport=VIEWPORT,
            record_video_dir=str(OUTPUT),
            record_video_size=VIEWPORT,
        )
        page = context.pages[0] if context.pages else context.new_page()
        page.goto("https://www.tiktok.com/login/phone-or-email/email")
        print(
            "Entrez l'email puis le mot de passe TikTok de @technoinno0 dans la fenêtre "
            "(les codes de vérification se lisent sur votre téléphone ou votre Chrome habituel)."
        )
        if not wait_for_tiktok_session(page, time.time() + 900):
            sys.exit("Connexion TikTok non détectée dans le délai imparti")
        page.goto(f"https://www.tiktok.com/@{HANDLE}")
        page.wait_for_timeout(8000)
        page.mouse.wheel(0, 400)
        page.wait_for_timeout(6000)
        video_path = Path(page.video.path())
        context.close()
    clip = OUTPUT / "clip-tiktok.webm"
    video_path.replace(clip)
    return clip


def phase5(job_id: str) -> Path:
    """Epilogue: the job page now shows the completed private post (no TikTok login)."""
    token = os.environ.get("STUDIO_TOKEN")
    if not token:
        sys.exit("STUDIO_TOKEN manquant dans l'environnement")
    OUTPUT.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=False, slow_mo=350)
        context = browser.new_context(
            viewport=VIEWPORT,
            record_video_dir=str(OUTPUT),
            record_video_size=VIEWPORT,
        )
        page = context.new_page()
        page.goto(ORIGIN + "/login", wait_until="networkidle")
        page.fill("input[name=password]", token)
        page.click("button[type=submit]")
        page.wait_for_url("**/admin")
        page.goto(f"{ORIGIN}/tiktok/post/{job_id}")
        page.wait_for_timeout(9000)
        video_path = Path(page.video.path())
        context.close()
        browser.close()
    clip = OUTPUT / "clip-epilogue.webm"
    video_path.replace(clip)
    return clip


def assemble() -> Path:
    candidates = (
        OUTPUT / "clip-studio.webm",
        OUTPUT / "clip-tiktok.webm",
        OUTPUT / "clip-epilogue.webm",
    )
    clips = [clip for clip in candidates if clip.is_file()]
    if not clips:
        sys.exit("Aucun clip enregistré")
    listing = OUTPUT / "clips.txt"
    listing.write_text("\n".join(f"file '{clip.resolve()}'" for clip in clips))
    target = OUTPUT / "tiktok-demo.mp4"
    inputs = []
    for clip in clips:
        inputs.extend(["-i", str(clip.resolve())])
    streams = "".join(f"[{index}:v]" for index in range(len(clips)))
    subprocess.run(
        [
            "ffmpeg", "-y", *inputs,
            "-filter_complex",
            f"{streams}concat=n={len(clips)}:v=1:a=0,scale=1280:800,fps=30[v]",
            "-map", "[v]", "-c:v", "libx264", "-crf", "28",
            "-movflags", "+faststart", "-an", str(target),
        ],
        check=True,
    )
    size = target.stat().st_size
    if size > 50 * 1024 * 1024:
        sys.exit(f"La vidéo dépasse 50 Mo ({size} octets) ; augmentez le crf")
    print(f"Vidéo prête : {target} ({size / 1024 / 1024:.1f} Mo)")
    return target


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "phase", choices=("phase1", "phase2", "phase3", "phase4", "phase5", "assemble")
    )
    parser.add_argument("--job", help="Id du job à publier dans la phase 1")
    args = parser.parse_args()
    if args.phase == "phase1":
        if not args.job:
            sys.exit("phase1 exige --job <id>")
        print("Clip studio :", phase1(args.job))
    elif args.phase in ("phase2", "phase3", "phase4"):
        clip = {"phase2": phase2, "phase3": phase3, "phase4": phase4}[args.phase]()
        print("Clip TikTok :", clip)
    elif args.phase == "phase5":
        if not args.job:
            sys.exit("phase5 exige --job <id>")
        print("Clip épilogue :", phase5(args.job))
    else:
        assemble()


if __name__ == "__main__":
    main()

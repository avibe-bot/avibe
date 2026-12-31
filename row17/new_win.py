import scene  # noqa: E402

app = App()  # noqa: F821
SHOTS.mkdir(parents=True, exist_ok=True)  # noqa: F821
page = []


def look(name, chat=None):
    """The App's own page: the setup first, then the chat."""
    try:
        if not page:
            page.append(Window())  # noqa: F821
        if chat and chat not in (page[0].read("location.pathname") or ""):
            page[0].read(f"location.assign('/chat/{chat}')")
            time.sleep(5)  # noqa: F821
        page[0].picture(name)
        return " ".join((page[0].read("document.body.innerText") or "").split())
    except (SystemExit, Exception) as error:  # noqa: BLE001
        return f"the page could not be read: {type(error).__name__} {str(error)[:120]}"


def setup():
    """What a person meets first: the card, and a "+" that opens the window all the same."""
    look("setup-0")
    if page and page[0].button("Get started"):
        page[0].press("Get started")
    said = ""
    for _ in range(40):
        said = look("setup-1")
        if "The download did not finish" in said:
            break
        time.sleep(1)  # noqa: F821
    must("It continues by itself once you are online" in said, f"the setup page says why nothing goes on: {said[:300]!r}")  # noqa: F821
    page[0].press("Add subscription or API Key")
    time.sleep(2)  # noqa: F821
    said = look("setup-2")
    must("Sign in with ChatGPT" in said, f"the window opens all the same: {said[-400:]!r}")  # noqa: F821


try:
    os.environ.update(HTTPS_PROXY=scene.line.open_line(), NO_PROXY="127.0.0.1,localhost")  # noqa: F821
    app.install(NEW, NEW_VERSION)  # noqa: F821
    scene.line.OFF_UNTIL[0] = time.monotonic() + 420  # noqa: F821
    app.start(NEW_VERSION)  # noqa: F821
    scene.first_day(scene.Service(app.origin), WORK, must, look, setup)  # noqa: F821
    app.quit()
except (SystemExit, Exception) as error:  # noqa: BLE001
    must(False, f"the walk did not come to its end: {type(error).__name__} {str(error)[:1500]}")  # noqa: F821
    for path in sorted((HOME / "logs").glob("*.log"))[-3:]:  # noqa: F821
        print(f"--- {path.name}", *path.read_text(encoding="utf-8", errors="replace").splitlines()[-15:], sep="\n", flush=True)
finally:
    print("\n".join(f"FACT {each}" for each in facts), flush=True)  # noqa: F821
    print("RESULT a new machine, Windows: " + ("GREEN" if not bad else f"RED {bad}"), flush=True)  # noqa: F821
os._exit(1 if bad else 0)  # noqa: F821

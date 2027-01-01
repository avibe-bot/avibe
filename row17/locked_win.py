import scene  # noqa: E402
import locked  # noqa: E402
import real_app  # noqa: E402

app = App()  # noqa: F821
SHOTS.mkdir(parents=True, exist_ok=True)  # noqa: F821
page = []


def look(name, chat):
    """The App's own page with this chat."""
    try:
        if not page:
            page.append(Window())  # noqa: F821
        if chat not in (page[0].read("location.pathname") or ""):
            page[0].read(f"location.assign('/chat/{chat}')")
            time.sleep(5)  # noqa: F821
        page[0].picture(name)
        return " ".join((page[0].read("document.body.innerText") or "").split())
    except (SystemExit, Exception) as error:  # noqa: BLE001
        return f"the page could not be read: {type(error).__name__} {str(error)[:120]}"


try:
    (WORK / "cwd").mkdir(exist_ok=True)  # noqa: F821
    real_app.config(HOME / "config/config.json", WORK / "cwd")  # noqa: F821
    app.install(NEW, NEW_VERSION)  # noqa: F821
    app.start(NEW_VERSION)  # noqa: F821
    locked.provider(scene.Service(app.origin))
    app.quit()
    print("    Claude Code on its own way:", locked.own_way(Path.home(), HOME / "config/config.json", [ROOT]), flush=True)  # noqa: F821
    app.start(NEW_VERSION)  # noqa: F821
    made = locked.chats(scene.Service(app.origin), WORK)  # noqa: F821
    app.quit()
    locked.KILL.set()
    app.start(NEW_VERSION)  # noqa: F821
    locked.locked(scene.Service(app.origin), made, must, look)  # noqa: F821
    app.quit()
except (SystemExit, Exception) as error:  # noqa: BLE001
    must(False, f"the walk did not come to its end: {type(error).__name__} {str(error)[:1500]}")  # noqa: F821
    for path in sorted((HOME / "logs").glob("*.log"))[-3:]:  # noqa: F821
        print(f"--- {path.name}", *path.read_text(encoding="utf-8", errors="replace").splitlines()[-25:], sep="\n", flush=True)
finally:
    locked.KILL.clear()
    print("\n".join(f"FACT {each}" for each in facts), flush=True)  # noqa: F821
    print(f"RESULT row h, the signed {NEW_VERSION}, Windows: " + ("GREEN" if not bad else f"RED {bad}"), flush=True)  # noqa: F821
os._exit(1 if bad else 0)  # noqa: F821

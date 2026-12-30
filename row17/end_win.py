import scene  # noqa: E402

app = App()  # noqa: F821
SHOTS.mkdir(parents=True, exist_ok=True)  # noqa: F821
try:
    os.environ.update(HTTPS_PROXY=scene.line.open_line(), NO_PROXY="127.0.0.1,localhost")  # noqa: F821
    app.install(OLD, OLD_VERSION)  # noqa: F821
    app.start(OLD_VERSION)  # noqa: F821
    old = scene.Service(app.origin)
    old.call("config", {"setup_completed": True, "language": "zh"})
    chat = scene.prepare(old, WORK)  # noqa: F821
    app.quit()
    app.install(NEW, NEW_VERSION)  # noqa: F821
    scene.line.RATE[0] = 625_000  # 5 Mbit/s from here on
    app.start(NEW_VERSION)  # noqa: F821
    page = []

    def look(name):
        try:
            if not page:
                page.append(Window())  # noqa: F821
                for _ in range(8):  # The App's own first navigation may come after ours.
                    page[0].read(f"location.pathname.startsWith('/chat/{chat}') || location.assign('/chat/{chat}')")
                    time.sleep(3)  # noqa: F821
                    if "CASE-M-N1" in (page[0].read("document.body.innerText") or ""):
                        break
            page[0].picture(name)
            return " ".join((page[0].read("document.querySelector('main')?.innerText ?? document.body.innerText") or "").split())
        except (SystemExit, Exception) as error:  # noqa: BLE001
            return f"the page could not be read: {type(error).__name__} {str(error)[:120]}"

    serves = os.environ.get("BEFORE_SERVES", "1") == "1"  # noqa: F821
    (scene.write_on if serves else scene.write_while_loading)(scene.Service(app.origin), chat, must, look)  # noqa: F821
    app.quit()
except (SystemExit, Exception) as error:  # noqa: BLE001
    must(False, f"the walk did not come to its end: {type(error).__name__} {str(error)[:1500]}")  # noqa: F821
    for path in sorted((HOME / "logs").glob("*.log"))[-3:]:  # noqa: F821
        print(f"--- {path.name}", *path.read_text(encoding="utf-8", errors="replace").splitlines()[-15:], sep="\n", flush=True)
finally:
    print("\n".join(f"FACT {each}" for each in facts), flush=True)  # noqa: F821
    print("RESULT row 17a, Windows: " + ("GREEN" if not bad else f"RED {bad}"), flush=True)  # noqa: F821
os._exit(1 if bad else 0)  # noqa: F821

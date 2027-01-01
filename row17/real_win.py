import scene  # noqa: E402
import real_app  # noqa: E402

app = App()  # noqa: F821
SHOTS.mkdir(parents=True, exist_ok=True)  # noqa: F821
try:
    (WORK / "cwd").mkdir(exist_ok=True)  # noqa: F821
    real_app.config(HOME / "config/config.json", WORK / "cwd")  # noqa: F821
    app.install(OLD, OLD_VERSION)  # noqa: F821
    app.start(OLD_VERSION)  # noqa: F821
    service = scene.Service(app.origin)
    real_app.take(service, scene.prepare(service, WORK), must)  # noqa: F821
    app.quit()
except (SystemExit, Exception) as error:  # noqa: BLE001
    must(False, f"the walk did not come to its end: {type(error).__name__} {str(error)[:1500]}")  # noqa: F821
    for path in sorted((HOME / "logs").glob("*.log"))[-3:]:  # noqa: F821
        print(f"--- {path.name}", *path.read_text(encoding="utf-8", errors="replace").splitlines()[-15:], sep="\n", flush=True)
finally:
    print("\n".join(f"FACT {each}" for each in facts), flush=True)  # noqa: F821
    print("RESULT the real list, the signed App 3.2.14 on Windows: " + ("GREEN" if not bad else f"RED {bad}"), flush=True)  # noqa: F821
os._exit(1 if bad else 0)  # noqa: F821

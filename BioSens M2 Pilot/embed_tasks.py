"""Include the participant page in flash so the browser can run offline."""
from pathlib import Path

Import("env")
project = Path(env.subst("$PROJECT_DIR"))
page = (project.parent / "BioSens task session" / "triple_games.html").read_text(encoding="utf-8-sig")
target = Path(env.subst("$BUILD_DIR")) / "generated" / "task_page.h"
target.parent.mkdir(parents=True, exist_ok=True)
header = 'static const char TASK_PAGE[] PROGMEM = R"BIOSENS(' + page + ')BIOSENS";\n'
if not target.exists() or target.read_text(encoding="utf-8") != header:
    target.write_text(header, encoding="utf-8")
env.Append(CPPPATH=[str(target.parent)])

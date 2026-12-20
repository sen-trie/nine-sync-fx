import argparse
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time


HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
TESTS = os.path.join(REPO, "tests")


def discover_tests():
    scripts = {}
    for path in sorted(Path(TESTS).glob("*/t_*.py")):
        name = path.stem.removeprefix("t_")
        if name in scripts:
            raise ValueError(f"Duplicate test name {name}: {scripts[name]} and {path}")
        scripts[name] = path
    if not scripts:
        raise RuntimeError("No regression scripts found")
    return scripts


BAD_LINE = re.compile(r"Traceback \(most recent call last\)|FAILED: (?!none)|\bFAILED\b(?!: none)")


def scrub(text, extra):
    for value, label in extra:
        if value:
            text = text.replace(value, label).replace(value.replace("\\", "/"), label)
    home = os.path.expanduser("~")
    text = text.replace(home, "~").replace(home.replace("\\", "/"), "~")
    return re.sub(r"(?i)[a-z]:[\\/]users[\\/][^\\/\s]+", "~", text)


def main(argv):
    scripts = discover_tests()
    parser = argparse.ArgumentParser(description="Run the NineSync FX regression suite with Blender 5.3 or newer.")
    parser.add_argument("--blender", default=os.environ.get("BLENDER"), help="Path to the Blender executable")
    parser.add_argument("--timeout", type=int, default=600, help="Timeout in seconds per test")
    parser.add_argument("--only", nargs="+", choices=sorted(scripts), help="Run the specified tests")
    args = parser.parse_args(argv)
    if not args.blender or not os.path.isfile(args.blender):
        parser.error("set --blender or BLENDER to a Blender 5.3+ executable")

    blender = os.path.abspath(args.blender)
    version = subprocess.run([blender, "--version"], capture_output=True, text=True, check=True)
    print("Blender:", version.stdout.splitlines()[0], flush=True)
    results = []
    with tempfile.TemporaryDirectory(prefix="ninesync_run_") as work:
        env = dict(os.environ)
        env["BLENDER_USER_RESOURCES"] = os.path.join(work, "resources")
        for variable in ("BLENDER_USER_CONFIG", "BLENDER_USER_SCRIPTS", "BLENDER_USER_DATAFILES",
                         "BLENDER_USER_EXTENSIONS"):
            env.pop(variable, None)
        env.update(TEMP=work, TMP=work, TMPDIR=work)
        scrub_map = [(work, "<work>"), (REPO, "<fx>"), (blender, "<blender>")]
        for name, script in scripts.items():
            if args.only and name not in args.only:
                continue
            command = [blender, "-b", "--factory-startup", "--offline-mode", "--python-exit-code", "1",
                       "--python-expr", "import sys; sys.dont_write_bytecode = True", "--python", str(script)]
            started = time.monotonic()
            try:
                done = subprocess.run(command, capture_output=True, text=True, errors="replace", env=env,
                                      timeout=args.timeout, cwd=TESTS)
                output = done.stdout + done.stderr
                bad = [line for line in output.splitlines() if BAD_LINE.search(line)]
                passed = done.returncode == 0 and not bad
            except subprocess.TimeoutExpired as error:
                output = (error.stdout or b"").decode(errors="replace")
                bad = [f"timeout after {args.timeout}s"]
                passed = False
            detail = f"{time.monotonic() - started:.0f}s"
            if not passed:
                tail = scrub("\n".join((bad + output.splitlines()[-12:])[:20]), scrub_map)
                detail += "\n" + tail
            results.append(passed)
            status = "PASS" if passed else "FAIL"
            print(f"{name:23s} {status}  {detail}", flush=True)

    passed = sum(results)
    failed = len(results) - passed
    print(f"\npass {passed}  fail {failed}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

#!/usr/bin/env python3
"""Build an iOS app and run an editable screenshot recipe on isolated simulators."""
import argparse
import copy
from datetime import datetime
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import struct
import subprocess
import sys
import time

WORKFLOW = Path(__file__).resolve().parent
ROOT = WORKFLOW.parent


def run(*args, log=None, check=True):
    command = [str(arg) for arg in args]
    if log:
        with log.open("w") as stream:
            result = subprocess.run(command, cwd=ROOT, stdout=stream, stderr=subprocess.STDOUT)
        if check and result.returncode:
            raise RuntimeError(f"Command failed; see {log}\n" + log.read_text()[-5000:])
        return result
    result = subprocess.run(command, cwd=ROOT, capture_output=True, text=True)
    if check and result.returncode:
        raise RuntimeError(f"Command failed: {' '.join(command)}\n{result.stderr or result.stdout}")
    return result


def simctl(*args, **kwargs):
    return run("xcrun", "simctl", *args, **kwargs)


def validate(recipe, path):
    for key in ("project", "scheme", "bundleIdentifier", "language", "locale"):
        if not isinstance(recipe.get(key), str) or not recipe[key]:
            raise ValueError(f"{key} must be a non-empty string.")
    project = (path.parent / recipe["project"]).resolve()
    if project.suffix not in (".xcodeproj", ".xcworkspace") or not project.is_dir():
        raise ValueError(f"Expected an existing .xcodeproj or .xcworkspace: {project}")
    recipe["project"] = str(project)
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", recipe.get("appEnvironmentPrefix", "SCREENSHOT")):
        raise ValueError("appEnvironmentPrefix must be a valid environment variable prefix.")
    arguments = recipe.get("launchArguments", [])
    if not isinstance(arguments, list) or not all(isinstance(arg, str) for arg in arguments):
        raise ValueError("launchArguments must be an array of strings.")
    if not isinstance(recipe.get("devices"), list) or not recipe["devices"]:
        raise ValueError("Provide at least one device.")
    for device in recipe["devices"]:
        if not isinstance(device.get("type"), str) or not device["type"]:
            raise ValueError("Each device requires a simulator type.")
        if device.get("orientation", "portrait") not in ("portrait", "landscape"):
            raise ValueError("Device orientation must be portrait or landscape.")
        if device.get("pose") not in (None, "closed", "open"):
            raise ValueError("Device pose must be closed or open.")
        if device.get("display") not in (None, "primary", "primary-1"):
            raise ValueError("Display must be primary or primary-1.")
        size = device.get("size")
        if not isinstance(size, list) or len(size) != 2 or not all(isinstance(n, int) and n > 0 for n in size):
            raise ValueError("Each device requires a positive [width, height] pixel size.")
    if "fixture" in recipe:
        if not isinstance(recipe["fixture"], str) or not recipe["fixture"]:
            raise ValueError("fixture must be a non-empty directory path.")
        fixture = (path.parent / recipe["fixture"]).resolve()
        if not fixture.is_dir():
            raise ValueError(f"Missing fixture directory: {fixture}")
        recipe["fixture"] = str(fixture)
    if not isinstance(recipe.get("shots"), list) or not recipe["shots"] or len(recipe["shots"]) > 10:
        raise ValueError("Provide 1–10 shots per recipe.")
    for key in ("shots", "devices"):
        names = [entry["name"] for entry in recipe[key]]
        if len(set(names)) != len(names) or not all(re.fullmatch(r"[a-zA-Z0-9_-]+", n) for n in names):
            raise ValueError(f"{key} names must be unique and use letters, numbers, - or _.")
    for shot in recipe["shots"]:
        if "screen" in shot and (not isinstance(shot["screen"], str) or not shot["screen"]):
            raise ValueError("screen must be a non-empty string.")
        if shot.get("orientation", "portrait") not in ("portrait", "landscape"):
            raise ValueError("Orientation must be portrait or landscape.")
        inputs = shot.get("inputs", {})
        if not isinstance(inputs, dict) or not all(isinstance(v, str) for v in inputs.values()):
            raise ValueError("inputs must be an object with string values.")
        if not isinstance(shot.get("steps"), list):
            raise ValueError("Each shot requires a steps array.")
        for step in shot["steps"]:
            action = step["action"]
            if action not in ("wait", "tap", "type", "swipe", "scrollTo", "pause", "assertValue"):
                raise ValueError(f"Unknown action: {action}")
            if action in ("wait", "tap", "type", "scrollTo", "assertValue") and not step.get("target"):
                raise ValueError(f"{action} requires a target.")
            if action in ("type", "assertValue") and not isinstance(step.get("text"), str):
                raise ValueError(f"{action} requires text.")
            if step.get("kind") not in (None, "button", "text", "textField", "textView", "scrollView"):
                raise ValueError("Unknown element kind.")
            if step.get("direction", "up") not in ("up", "down", "left", "right"):
                raise ValueError("Unknown swipe direction.")
            if not isinstance(step.get("count", 1), int) or not 1 <= step.get("count", 1) <= 50:
                raise ValueError("count must be between 1 and 50.")
            if not 0 < step.get("seconds", 1) <= 60:
                raise ValueError("seconds must be between 0 and 60.")
    return recipe


def configure_test_environment(node, recipe_path):
    if isinstance(node, dict):
        if "TestBundlePath" in node:
            node.setdefault("EnvironmentVariables", {})["SCREENSHOT_RECIPE"] = str(recipe_path)
        for value in node.values():
            configure_test_environment(value, recipe_path)
    elif isinstance(node, list):
        for value in node:
            configure_test_environment(value, recipe_path)


def export(result, destination, device, recipe):
    attachments = destination / "attachments"
    run("xcrun", "xcresulttool", "export", "attachments", "--path", result, "--output-path", attachments)
    manifest = json.loads((attachments / "manifest.json").read_text())
    found = {}
    def named(actual, expected, extension):
        return re.fullmatch(re.escape(expected) + r"(?:_\d+_[0-9A-Fa-f-]{36})?(?:\." + extension + ")?", actual)
    for test in manifest:
        for attachment in test["attachments"]:
            name = attachment.get("suggestedHumanReadableName", "")
            for shot in recipe["shots"]:
                if named(name, f"ui-{shot['name']}", "txt"):
                    shutil.copyfile(attachments / attachment["exportedFileName"], destination / f"{shot['name']}-ui.txt")
                if named(name, f"capture-{shot['name']}", "png"):
                    found[shot["name"]] = attachments / attachment["exportedFileName"]
    for shot in recipe["shots"]:
        source = found.get(shot["name"])
        if not source:
            raise RuntimeError(f"Missing capture {shot['name']}; inspect {attachments}")
        data = source.read_bytes()
        if data[:8] != b"\x89PNG\r\n\x1a\n":
            raise RuntimeError(f"Capture is not a PNG: {source}")
        width, height = struct.unpack(">II", data[16:24])
        expected = device["size"]
        if shot.get("orientation") == "landscape":
            expected = expected[::-1]
        if [width, height] != expected or data[25] not in (0, 2):
            raise RuntimeError(f"Invalid size or alpha channel: {source} ({width}×{height}, color type {data[25]})")
        shutil.copyfile(source, destination / f"{shot['name']}.png")
    shutil.rmtree(attachments)


def capture_run(arguments, log, udid, display, exchange):
    with log.open("w") as stream:
        process = subprocess.Popen([str(a) for a in arguments], cwd=ROOT, stdout=stream, stderr=subprocess.STDOUT)
        try:
            while process.poll() is None:
                if exchange:
                    for request in exchange.glob("*.request"):
                        temporary = request.with_suffix(".partial.png")
                        simctl("io", udid, "screenshot", "--display", display, temporary)
                        temporary.replace(request.with_suffix(".png"))
                        request.unlink()
                time.sleep(0.1)
            if process.returncode:
                raise RuntimeError(f"Capture failed; see {log}\n" + log.read_text()[-5000:])
        finally:
            if process.poll() is None:
                process.terminate()
                process.wait()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--recipe", type=Path, default=WORKFLOW / "recipe.json")
    parser.add_argument("--device", action="append", help="Capture only this recipe device name; repeatable")
    parser.add_argument("--shot", action="append", help="Capture only this shot name; repeatable")
    parser.add_argument("--output", type=Path, help="New output directory; defaults to a timestamp under build/screenshots")
    parser.add_argument("--runtime", help="Installed simulator runtime identifier; defaults to newest iOS")
    parser.add_argument("--validate", action="store_true", help="Check recipe and fixtures without building")
    parser.add_argument("--sync-appscreens", action="store_true", help="After capture, refresh existing AppScreens project images")
    parser.add_argument("--appscreens-config", type=Path, default=WORKFLOW / "appscreens.json",
                        help="Project mapping to use with --sync-appscreens")
    args = parser.parse_args()
    recipe = validate(json.loads(args.recipe.read_text()), args.recipe.resolve())
    for option, key in ((args.device, "devices"), (args.shot, "shots")):
        if option:
            unknown = set(option) - {entry["name"] for entry in recipe[key]}
            if unknown:
                raise ValueError(f"Unknown {key}: {', '.join(sorted(unknown))}")
            recipe[key] = [entry for entry in recipe[key] if entry["name"] in option]
    if args.validate:
        print(f"Valid recipe: {len(recipe['shots'])} shots × {len(recipe['devices'])} devices")
        return
    if args.sync_appscreens and not os.environ.get("APPSCREENS_API_KEY"):
        raise ValueError("Set APPSCREENS_API_KEY to an AppScreens Projects only API key before using --sync-appscreens.")
    os.environ.setdefault("DEVELOPER_DIR", "/Applications/Xcode.app/Contents/Developer")
    inventory = json.loads(simctl("list", "--json").stdout)
    runtimes = [r for r in inventory["runtimes"] if r.get("isAvailable") and "iOS" in r["name"]]
    if args.runtime:
        runtimes = [r for r in runtimes if r["identifier"] == args.runtime]
    device_runtimes = {}
    for device in recipe["devices"]:
        compatible = [r for r in runtimes if device["type"] in
                      {d["name"] for d in r.get("supportedDeviceTypes", inventory["devicetypes"])}]
        if not compatible:
            raise ValueError(f"No installed iOS runtime supports {device['type']}. Install one in Xcode Settings → Components.")
        device_runtimes[device["name"]] = max(compatible, key=lambda r: tuple(int(p) for p in r["version"].split(".")))
    types = {d["name"]: d["identifier"] for d in inventory["devicetypes"]}
    for device in recipe["devices"]:
        if device["type"] not in types:
            raise ValueError(f"Simulator type unavailable: {device['type']}")
    output = (args.output or ROOT / "build/screenshots" / datetime.now().strftime("%Y%m%d-%H%M%S")).resolve()
    output.mkdir(parents=True, exist_ok=False)
    resolved_recipe = output / "recipe.json"
    resolved_recipe.write_text(json.dumps(recipe, indent=2) + "\n")
    derived = output / "DerivedData"
    project = Path(recipe["project"])
    project_flag = "-workspace" if project.suffix == ".xcworkspace" else "-project"
    simulator_name = f"{project.stem} Capture"
    print(f"Building screenshot runner. Output: {output}", flush=True)
    run("xcodebuild", project_flag, project, "-scheme", recipe["scheme"],
        "-configuration", "Debug", "-destination", "generic/platform=iOS Simulator",
        "-derivedDataPath", derived, "CODE_SIGNING_ALLOWED=NO", "build-for-testing", log=output / "build.log")
    test_runs = list((derived / "Build/Products").glob("*.xctestrun"))
    if len(test_runs) != 1:
        raise RuntimeError(f"Expected one .xctestrun from the screenshot scheme, found {len(test_runs)}.")
    original = test_runs[0]
    # Keep beside the original: __TESTROOT__ paths are relative to the xctestrun.
    configured = original.with_name("ScreenshotCapture-configured.xctestrun")
    for device in recipe["devices"]:
        print(f"Capturing {device['name']} on {device['type']}…", flush=True)
        destination = output / device["name"]
        destination.mkdir()
        runtime = device_runtimes[device["name"]]
        device_recipe = copy.deepcopy(recipe)
        device_recipe["captureSize"] = device["size"]
        exchange = destination / "display-captures" if device.get("display") else None
        if exchange:
            exchange.mkdir()
            device_recipe["captureDirectory"] = str(exchange)
        for shot in device_recipe["shots"]:
            shot.setdefault("orientation", device.get("orientation", "portrait"))
        device_recipe_path = destination / "recipe.json"
        device_recipe_path.write_text(json.dumps(device_recipe, indent=2) + "\n")
        configuration = plistlib.loads(original.read_bytes())
        configure_test_environment(configuration, device_recipe_path)
        configured.write_bytes(plistlib.dumps(configuration))
        udid = simctl("create", f"{simulator_name} {device['name']}", types[device["type"]], runtime["identifier"]).stdout.strip()
        try:
            simctl("boot", udid)
            simctl("bootstatus", udid, "-b")
            if device.get("pose"):
                print(f"\nIn Xcode Device Hub, select {simulator_name} {device['name']} ({udid}).", flush=True)
                try:
                    input(f"Click {device['pose'].title()} below the device, then press Return here to capture: ")
                except EOFError:
                    raise RuntimeError("Duo pose setup requires an interactive terminal. Run this command in Terminal and follow the Device Hub prompt.")
            simctl("spawn", udid, "defaults", "write", "com.apple.keyboard.preferences",
                   "DidShowContinuousPathIntroduction", "-bool", "YES")
            simctl("status_bar", udid, "override", "--time", "9:41", "--dataNetwork", "wifi",
                   "--wifiMode", "active", "--wifiBars", "3", "--batteryState", "charged", "--batteryLevel", "100")
            result = destination / "capture.xcresult"
            capture_run(["xcodebuild", "test-without-building", "-xctestrun", configured,
                         "-destination", f"platform=iOS Simulator,id={udid}", "-parallel-testing-enabled", "NO",
                         "-resultBundlePath", result], destination / "capture.log", udid, device.get("display"), exchange)
            export(result, destination, device, device_recipe)
        finally:
            simctl("shutdown", udid, check=False)
            simctl("delete", udid, check=False)
    (output / "run.json").write_text(json.dumps({
        "runtimes": {name: runtime["identifier"] for name, runtime in device_runtimes.items()}, "xcode": run("xcodebuild", "-version").stdout.strip(),
        "commit": run("git", "rev-parse", "HEAD", check=False).stdout.strip() or None,
        "workingTree": run("git", "status", "--short", check=False).stdout,
    }, indent=2) + "\n")
    print(f"Finished. PNGs are in {output}/<device>/", flush=True)
    if args.sync_appscreens:
        command = [sys.executable, str(WORKFLOW / "sync-appscreens.py"), str(output),
                   "--config", str(args.appscreens_config.resolve()), "--apply"]
        if args.device or args.shot:
            command.append("--allow-partial")
        subprocess.run(command, cwd=ROOT, check=True)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, OSError, RuntimeError, EOFError, subprocess.CalledProcessError) as error:
        sys.exit(str(error))

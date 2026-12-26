#!/usr/bin/env python
"""通过 Fluent Watertight 工作流批量评估并寻优网格。"""

import hashlib
import logging
import weakref
import json
import csv
import copy
import sys
sys.dont_write_bytecode = True
import traceback
from datetime import datetime
from types import SimpleNamespace
from threading import Lock, Thread
import locale
import math
import os
from pathlib import Path
from queue import Empty, Queue
import re
import shutil
import subprocess
from tempfile import NamedTemporaryFile, TemporaryDirectory
from threading import Event
import time
# Double-click startup uses only the standard library until dependencies are verified.
FLAGS=getattr(subprocess,"CREATE_NO_WINDOW",0)
_BOOT_TITLE="脚本 05 · 启动环境检查"
_BOOT_READY="--mesh05-runtime"
_BOOT_PACKAGES={
    "numpy":"numpy",
    "PIL.ImageTk":"Pillow",
    "matplotlib.backends.backend_tkagg":"matplotlib",
    "scipy.stats":"scipy",
    "sklearn.gaussian_process":"scikit-learn",
}


def _boot_python_paths():
    yield Path(sys.executable)
    if os.name != "nt":
        return
    # pythonw shares the same installation; use the console executable for probes.
    yield Path(sys.executable).with_name("python.exe")
    for name in ("python.exe", "python3.exe"):
        found = shutil.which(name)
        if found:
            yield Path(found)
    py = shutil.which("py.exe")
    if py:
        try:
            listed = subprocess.run([py, "-0p"], capture_output=True, timeout=5, creationflags=FLAGS)
            for line in listed.stdout.decode(locale.getpreferredencoding(False), "replace").splitlines():
                match = re.search(r'((?:[A-Za-z]:\\|\\\\).*?\.exe)\s*"?\s*$', line, re.I)
                if match:
                    yield Path(match[1])
        except (OSError, subprocess.TimeoutExpired):
            pass
    # PEP 514 registrations also cover installations that never added themselves to PATH.
    try:
        import winreg
    except ImportError:
        return
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
            try:
                with winreg.OpenKey(hive, r"Software\Python", 0, winreg.KEY_READ | view) as root:
                    for i in range(winreg.QueryInfoKey(root)[0]):
                        company = winreg.EnumKey(root, i)
                        with winreg.OpenKey(root, company) as releases:
                            for j in range(winreg.QueryInfoKey(releases)[0]):
                                tag = winreg.EnumKey(releases, j)
                                try:
                                    with winreg.OpenKey(releases, tag + r"\InstallPath") as install:
                                        try:
                                            value = winreg.QueryValueEx(install, "ExecutablePath")[0]
                                            if value:
                                                yield Path(value)
                                        except OSError:
                                            yield Path(winreg.QueryValueEx(install, "")[0]) / "python.exe"
                                except OSError:
                                    continue
            except OSError:
                continue


def _boot_select_python():
    seen = set()
    for original in _boot_python_paths():
        candidate = (original.with_name("python.exe")
                     if original.name.lower() == "pythonw.exe" else original)
        key = os.path.normcase(str(candidate))
        if key in seen or not candidate.is_file() or "windowsapps" in str(candidate).lower():
            continue
        seen.add(key)
        try:
            probe = subprocess.run(
                [str(candidate), "-I", "-B", "-c",
                 "import sys,struct,tkinter,venv; "
                 "sys.exit(0 if sys.version_info >= (3,11) and struct.calcsize('P') == 8 else 1)"],
                capture_output=True, timeout=8, creationflags=FLAGS)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if probe.returncode == 0:
            return candidate
    raise RuntimeError("未找到带 Tkinter 的 64 位 Python 3.11 或更高版本。"
                       "\n请安装完整版 Python（包含 Tcl/Tk），再双击脚本。")


def _boot_same_python(python):
    current = Path(sys.executable)
    if current.name.lower() == "pythonw.exe":
        current = current.with_name("python.exe")
    # Compare the paths, not the underlying executable: a venv can share the binary.
    return os.path.normcase(os.path.abspath(python)) == os.path.normcase(os.path.abspath(current))


def _boot_restart(python):
    command = [str(python), "-B", str(Path(__file__).resolve()), *sys.argv[1:]]
    if _BOOT_READY not in command[3:]:
        command.append(_BOOT_READY)
    subprocess.Popen(command, creationflags=FLAGS)


def _boot_run(python, args, timeout, temp_dir=None):
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
    if temp_dir is not None:
        env.update(TEMP=str(temp_dir), TMP=str(temp_dir), TMPDIR=str(temp_dir))
    return subprocess.run([str(python), "-I", "-B", *args], capture_output=True,
                          text=True, encoding="utf-8", errors="replace",
                          timeout=timeout, creationflags=FLAGS,
                          env=env)


def _boot_check_packages(python):
    # Probe real imports in a fresh process, including binary extensions.
    probe = '''
import importlib, importlib.util, json, sys
result = {}
for module in sys.argv[1:]:
    try:
        if importlib.util.find_spec(module.split(".")[0]) is None:
            result[module] = None
        else:
            importlib.import_module(module)
    except Exception as error:
        result[module] = type(error).__name__ + ": " + str(error)
print(json.dumps(result, ensure_ascii=True))
'''
    result = _boot_run(python, ["-c", probe, *_BOOT_PACKAGES], 45)
    if result.returncode or not result.stdout.strip():
        raise RuntimeError("检查 Python 库失败：\n" + result.stderr.strip()[-1400:])
    return json.loads(result.stdout.strip().splitlines()[-1])


def _boot_runtime(python):
    workspace=Path(os.environ.get("LOCALAPPDATA") or (Path.home()/".cache"))/"Fluent241Mesh05"
    key=hashlib.sha256(os.path.normcase(str(python.resolve())).encode("utf-8")).hexdigest()[:16]
    return workspace/f"runtime-{key}"


def _boot_requirements(python,status):
    if not _boot_check_packages(python):
        return python
    if _BOOT_READY in sys.argv and sys.prefix!=sys.base_prefix:
        raise RuntimeError("切换后的独立环境仍有库无法导入，请查看错误后重试。")
    runtime=_boot_runtime(python)
    runtime.parent.mkdir(parents=True,exist_ok=True)
    env_python=runtime/("Scripts/python.exe" if os.name=="nt" else "bin/python")
    if not env_python.is_file() or not (runtime/"pyvenv.cfg").is_file():
        status.put("发现缺失或损坏的库，正在创建独立 Python 环境…")
        result=_boot_run(python,["-m","venv",str(runtime)],180)
        if result.returncode:
            raise RuntimeError("无法创建脚本 05 的独立环境：\n"+(result.stderr or result.stdout).strip()[-1800:])
    failed=_boot_check_packages(env_python)
    if failed:
        status.put("正在自动安装："+ "、".join(_BOOT_PACKAGES[key] for key in failed))
        pip=_boot_run(env_python,["-m","pip","--version"],20)
        if pip.returncode:
            pip=_boot_run(env_python,["-m","ensurepip","--upgrade"],120)
            if pip.returncode:
                raise RuntimeError("无法初始化 pip：\n"+(pip.stderr or pip.stdout).strip()[-1800:])
        args=["-m","pip","install","--disable-pip-version-check","--no-input","--timeout","20","--retries","2"]
        if any(value is not None for value in failed.values()):
            args+=["--upgrade","--force-reinstall"]
        args+=list(dict.fromkeys(_BOOT_PACKAGES[key] for key in failed))
        result=_boot_run(env_python,args,600)
        if result.returncode:
            raise RuntimeError("依赖自动安装失败，请检查网络或 pip 设置后再双击。\n"+
                               (result.stderr or result.stdout).strip()[-1800:])
    remaining=_boot_check_packages(env_python)
    if remaining:
        details="\n".join(f"{_BOOT_PACKAGES[k]}：{v or '未安装'}" for k,v in remaining.items())
        raise RuntimeError("独立环境仍有库无法导入：\n"+details[:1800])
    return env_python


def _boot_progress(root, tk, ttk, status, action):
    panel = tk.Toplevel(root)
    panel.title(_BOOT_TITLE)
    panel.resizable(False, False)
    panel.protocol("WM_DELETE_WINDOW", lambda: None)
    text = tk.StringVar(panel, "正在检查 Python 库…")
    ttk.Label(panel, textvariable=text, padding=(20, 14)).pack(anchor="w")
    bar = ttk.Progressbar(panel, mode="indeterminate", length=360)
    bar.pack(padx=20, pady=(0, 16))
    bar.start(12)
    result = Queue()

    def run():
        try:
            result.put((action(), None))
        except Exception as error:
            result.put((None, error))

    def poll():
        try:
            while True:
                text.set(status.get_nowait())
        except Empty:
            pass
        if result.empty():
            panel.after(100, poll)
        else:
            panel.destroy()

    Thread(target=run, daemon=True).start()
    panel.after(100, poll)
    root.wait_window(panel)
    value, error = result.get_nowait()
    if error is not None:
        raise error
    return value


def _boot_notice(error):
    if os.name == "nt":
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, str(error), _BOOT_TITLE, 0x10 | 0x10000)
    else:
        print(str(error), file=sys.stderr)


def _bootstrap_before_imports():
    gui="--check-environment" not in sys.argv
    root=None
    try:
        python=_boot_select_python()
        if not _boot_same_python(python):
            if _BOOT_READY in sys.argv:
                raise RuntimeError("选定的 Python 无法启动，请检查安装路径。")
            _boot_restart(python)
            return False
        status=Queue()
        if gui:
            import tkinter as tk
            from tkinter import ttk
            root=tk.Tk()
            root.withdraw()
            target=_boot_progress(root,tk,ttk,status,lambda:_boot_requirements(python,status))
        else:
            target=_boot_requirements(python,status)
        if not _boot_same_python(target):
            _boot_restart(target)
            return False
        return True
    except Exception as error:
        if gui: _boot_notice(str(error))
        else: print(str(error),file=sys.stderr)
        raise SystemExit(1)
    finally:
        if root is not None:
            root.destroy()


if __name__=="__main__" and "--self-test" not in sys.argv:
    if not _bootstrap_before_imports():
        raise SystemExit(0)


import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import numpy as np
from PIL import Image, ImageDraw, ImageTk

# Embedded CAD helpers: 05 is deliberately independent of the separate 04 program.
# Imported from the local project's existing implementation; the geometry and viewer
# behavior remain identical.
SPACECLAIM_SCRIPT = r'''
import json
import traceback
from System.Collections.Generic import List
from SpaceClaim.Api.API_VERSION import Document, Group, IDocObject
from SpaceClaim.Api.API_VERSION.Modeler import TessellationOptions

def bodies_in(part, path):
    for body in part.Bodies:
        yield body, path
    for index, component in enumerate(part.Components, 1):
        if component.Content is not None:
            name = component.Name or ("Component " + str(index))
            for entry in bodies_in(component.Content, path + [name]):
                yield entry

def read_faces(doc):
    faces = []
    # The triangles are for display only. CAD face references are saved separately.
    if doc.MainPart.Components.Count:
        options = TessellationOptions(0.00012, 0.32)
    else:
        options = TessellationOptions(0.00002, 0.16)
    for body, path in bodies_in(doc.MainPart, []):
        # Tessellate master geometry and place each occurrence in assembly space.
        shape = (body.Master if path else body).Shape
        tessellations = shape.GetTessellation(None, options)
        transform = body.TransformToMaster.Inverse if path else None
        for face in body.Faces:
            mesh = tessellations[(face.Master if path else face).Shape]
            points = [transform * v.Position if transform is not None else v.Position for v in mesh.Vertices]
            positions = [[p.X, p.Y, p.Z] for p in points]
            facets = [[f.Vertex0, f.Vertex1, f.Vertex2] for f in mesh.Facets]
            if not facets:
                raise ValueError("Could not generate a preview for a CAD face.")
            faces.append({"id": face.Moniker.ToString(), "points": positions, "facets": facets,
                          "component": " / ".join(path)})
    if not faces:
        raise ValueError("The STEP file contains no usable CAD faces.")
    doc.SaveAs(config["snapshot"])
    return {"faces": faces}

def save_groups(doc):
    part = doc.MainPart
    faces_by_id = dict((face.Moniker.ToString(), face)
                       for body, _ in bodies_in(part, []) for face in body.Faces)
    # STEP imports can carry placeholder groups such as NONE. The output
    # contains only the explicit assignments made in the naming window.
    for group in list(part.Groups):
        group.Delete()
    found = set()
    for name, ids in config["groups"]:
        members = List[IDocObject]()
        for key in ids:
            if key in found:
                raise ValueError("A face has been assigned to more than one group.")
            face = faces_by_id.get(key)
            if face is None:
                raise ValueError("A saved face reference could not be resolved.")
            members.Add(face)
            found.add(key)
        if Group.Create(part, name, members) is None:
            raise ValueError("Could not create group " + name)
    result = dict((g.Name, g.Members.Count) for g in part.Groups)
    for name, ids in config["groups"]:
        if result.get(name) != len(ids):
            raise ValueError("Group membership verification failed for " + name)
    doc.SaveAs(config["output"])
    return {"groups": result}

try:
    doc = Document.Open(config["source"], None)
    result = read_faces(doc) if config["action"] == "import" else save_groups(doc)
except:
    result = {"error": traceback.format_exc()}
with open(config["result"], "w") as report:
    json.dump(result, report, ensure_ascii=True)
'''

def find_spaceclaim():
    roots = [Path(value) for key, value in os.environ.items() if re.fullmatch(r"AWP_ROOT\d+", key)]
    roots += [Path(r"D:\Program\ANSYS\v241")]
    roots += [Path(os.environ[key]) / "ANSYS Inc" / "v241" for key in ("ProgramFiles", "ProgramW6432") if os.environ.get(key)]
    for root in sorted(set(roots), reverse=True):
        executable = root / "scdm" / "SpaceClaim.exe"
        version = "V" + root.name.lstrip("vV")
        if executable.is_file() and (executable.parent / ("SpaceClaim.Api." + version)).is_dir():
            return executable, version
    raise FileNotFoundError("未找到 SpaceClaim。请确认已安装 Ansys SpaceClaim。")

class ModelView(tk.Canvas):
    """用从 SpaceClaim 读出的三角片预览原始 CAD 面，点击时返回面序号。"""

    def __init__(self, parent, faces, select):
        super().__init__(parent, background="#e7edf4", highlightthickness=0)
        self.select = select
        triangles = [np.asarray(face["points"], dtype=float)[face["facets"]] for face in faces]
        self.numbers = np.repeat(np.arange(len(faces)), [len(facets) for facets in triangles])
        ends = np.cumsum([len(triangle) for triangle in triangles])
        self.face_triangles = np.split(np.arange(len(self.numbers)), ends[:-1])
        self.xyz = np.concatenate(triangles)
        points = self.xyz.reshape(-1, 3)
        low, high = points.min(axis=0), points.max(axis=0)
        self.xyz -= (low + high) / 2
        self.span = max(np.linalg.norm(high - low), 1e-12)
        crosses = np.cross(self.xyz[:, 1] - self.xyz[:, 0], self.xyz[:, 2] - self.xyz[:, 0])
        lengths = np.linalg.norm(crosses, axis=1)
        self.normals = crosses / np.maximum(lengths[:, None], 1e-25)
        self.selected = set()
        self.isolated = False
        self.origin = None
        self.pan_gesture = False
        self.dragged = False
        self.pending = None
        self.face_mask = None
        self.labels = []
        self.preview_image = None
        self.image_item = self.create_image(0, 0, anchor="nw")
        self.reset()
        self.bind("<Configure>", self.schedule_draw)
        self.bind("<ButtonPress-1>", self.press)
        self.bind("<B1-Motion>", self.drag)
        self.bind("<ButtonRelease-1>", self.release)
        self.bind("<MouseWheel>", self.wheel)

    def reset(self):
        self.yaw, self.pitch, self.zoom = -.30, .45, 1.0
        self.pan_x, self.pan_y = 0, 0
        self.schedule_draw()

    def schedule_draw(self, _event=None):
        if self.pending is None:
            self.pending = self.after(16, self.draw)

    def destroy(self):
        if self.pending is not None:
            self.after_cancel(self.pending)
        super().destroy()

    def press(self, event):
        self.origin = event.x, event.y
        self.pan_gesture = bool(event.state & 0x0004)
        self.dragged = False

    def drag(self, event):
        if self.origin is None:
            return
        x, y = self.origin
        dx, dy = event.x - x, event.y - y
        if not self.dragged and abs(dx) + abs(dy) < 4:
            return
        self.dragged = True
        self.origin = event.x, event.y
        if self.pan_gesture:
            self.pan_x += dx
            self.pan_y += dy
        else:
            self.yaw += dx * .009
            self.pitch += dy * .009
        self.schedule_draw()

    def release(self, event):
        if self.origin is None:
            return
        self.origin = None
        multi = self.pan_gesture
        self.pan_gesture = False
        if self.dragged:
            self.dragged = False
            self.schedule_draw()
            return
        number = self.face_at(event.x, event.y)
        if number is not None:
            self.select(number, multi)

    def wheel(self, event):
        self.zoom = min(30, max(.15, self.zoom * 1.16 ** (event.delta / 120)))
        self.schedule_draw()

    def face_at(self, x, y):
        for face, a, b in self.labels:
            if (x-a)**2 + (y-b)**2 <= 11**2:
                return face
        if self.face_mask is not None and 0 <= x < self.face_mask.width and 0 <= y < self.face_mask.height:
            index = self.face_mask.getpixel((int(x), int(y)))
            return index - 1 if index else None

    def draw(self):
        self.pending = None
        self.delete("face_label")
        w, h = self.winfo_width(), self.winfo_height()
        ca, sa = math.cos(self.yaw), math.sin(self.yaw)
        cb, sb = math.cos(self.pitch), math.sin(self.pitch)
        rotation = np.array([[ca, sa*sb, sa*cb], [0, cb, -sb], [-sa, ca*sb, ca*cb]])
        view = self.xyz @ rotation.T
        pixels = view[..., :2] * (self.zoom * .85 * min(w, h) / self.span)
        pixels[..., 0] += w / 2 + self.pan_x
        pixels[..., 1] = h / 2 + self.pan_y - pixels[..., 1]
        light = .72 + .28 * np.abs((self.normals @ rotation.T)[:, 2])
        selected = np.isin(self.numbers, tuple(self.selected))
        bases = np.where(selected[:, None], (39, 157, 174), (133, 158, 183))
        colors = (bases * light[:, None]).astype(np.uint8)
        low, high = pixels.min(axis=1), pixels.max(axis=1)
        visible = (high[:, 0] >= 0) & (high[:, 1] >= 0) & (low[:, 0] < w) & (low[:, 1] < h)
        if self.isolated:
            visible &= selected
        order = np.flatnonzero(visible)
        depth = view[..., 2].mean(axis=1)
        order = order[np.argsort(depth[order])]
        coords = np.rint(pixels[order]).astype(np.int32).reshape(-1, 6).tolist()
        colors = colors[order].tolist()
        faces = (self.numbers[order] + 1).tolist()
        preview = Image.new("RGB", (w, h), "#e7edf4")
        paint = ImageDraw.Draw(preview)
        # Keep one Tk image instead of hundreds of canvas objects per part.
        for triangle, color in zip(coords, colors):
            paint.polygon(triangle, fill=tuple(color))
        self.preview_image = ImageTk.PhotoImage(preview, master=self)
        self.itemconfigure(self.image_item, image=self.preview_image)
        self.labels = []
        self.face_mask = None
        if not self.dragged:
            self.face_mask = Image.new("I", (w, h))
            pick = ImageDraw.Draw(self.face_mask)
            for triangle, face in zip(coords, faces):
                pick.polygon(triangle, fill=face)
            self.draw_labels(pixels, visible, w, h)

    def draw_labels(self, pixels, visible, w, h):
        a, b = pixels[:, 1] - pixels[:, 0], pixels[:, 2] - pixels[:, 0]
        area = np.abs(a[:, 0]*b[:, 1] - a[:, 1]*b[:, 0])
        centers = pixels.mean(axis=1)
        for face in sorted(range(len(self.face_triangles)), key=lambda n: n not in self.selected):
            indices = self.face_triangles[face]
            indices = indices[visible[indices] & (area[indices] > .6)]
            for i in indices[np.argsort(area[indices])[-25:][::-1]]:
                x, y = centers[i]
                if not (12 < x < w-12 and 12 < y < h-12):
                    continue
                if self.face_mask.getpixel((int(x), int(y))) != face + 1:
                    continue
                if any(abs(x-a) < 23 and abs(y-b) < 19 for _, a, b in self.labels):
                    continue
                self.labels.append((face, x, y))
                self.create_oval(x-11, y-11, x+11, y+11, fill="#182c42", outline="#ffffff", tags=("face_label",))
                self.create_text(x, y, text=face+1, fill="#ffffff", tags=("face_label",))
                break
cad = SimpleNamespace(SPACECLAIM_SCRIPT=SPACECLAIM_SCRIPT, ModelView=ModelView,
                      find_spaceclaim=find_spaceclaim)
CAD_IMPORT_ERROR = None


PREPARE_REFINEMENT = r'''
from SpaceClaim.Api.API_VERSION.Geometry import Point

def make_group(part, name, objects):
    selected = List[IDocObject]()
    for obj in objects:
        selected.Add(obj)
    if selected.Count and Group.Create(part, name, selected) is None:
        raise RuntimeError("Could not create " + name)

doc = Document.Open(config["source"], None)
part = doc.MainPart
root_bodies = list(part.Bodies)
faces = dict((face.Moniker.ToString(), face)
             for body, _ in bodies_in(part, []) for face in body.Faces)
measures = config["rules"]
original = {}
groups = {}
for group in part.Groups:
    members = list(group.Members)
    ids = set(m.Moniker.ToString() for m in members)
    if ids and ids.issubset(set(faces)):
        groups[group.Name] = (group, ids)
        for key in ids:
            original.setdefault(key, []).append(group.Name)

splits = {}
resolved = []
used = set(group.Name for group in part.Groups)
for index, rule in enumerate(measures, 1):
    names = rule.get("labels", [])
    if rule["kind"] == "faces":
        chosen = {}
        for key in rule["ids"]:
            if key not in faces:
                raise ValueError("Selected CAD face no longer matches the input document.")
            candidates = original.get(key, [])
            if len(candidates) > 1:
                raise ValueError("A selected face belongs to multiple existing named selections. Use a face-group rule for it.")
            chosen.setdefault(candidates[0] if candidates else "", set()).add(key)
        names = []
        for parent, ids in sorted(chosen.items()):
            if parent and ids == groups[parent][1]:
                names.append(parent)
                continue
            name = (parent or "wall") + "_refine_" + str(index)
            while name in used:
                name += "_"
            used.add(name)
            splits.setdefault(parent, []).append((name, ids))
            names.append(name)
    elif rule["kind"] == "box":
        name = "local_zone_" + str(index) + "-boi"
        before = part.Bodies.Count
        BlockBody.Create(Point.Create(*rule["low"]), Point.Create(*rule["high"]), ExtrudeType.ForceIndependent)
        if part.Bodies.Count != before + 1:
            raise RuntimeError("Could not create volume refinement box.")
        part.Bodies[before].Name = name
        names = [name]
    elif rule["kind"] == "body":
        match = [body for body in root_bodies if body.Name == rule["body"]]
        if not match and rule["body"].isdigit() and 1 <= int(rule["body"]) <= len(root_bodies):
            match = [root_bodies[int(rule["body"])-1]]
        if len(match) != 1:
            raise ValueError("Enter a unique root body name or body number. Available: " +
                             ", ".join(str(i+1)+": "+body.Name for i, body in enumerate(root_bodies)))
        body = match[0]
        if any(face.Moniker.ToString() in original for face in body.Faces):
            raise ValueError("An influence body cannot use faces already assigned to boundary groups.")
        name = "local_zone_" + str(index) + "-boi"
        body.Name = name
        names = [name]
    resolved.append(names)

for parent, regions in splits.items():
    if parent:
        group, old = groups[parent]
        group.Delete()
        left = old.difference(*[ids for _, ids in regions])
        make_group(part, parent, [faces[key] for key in left])
    for name, ids in regions:
        make_group(part, name, [faces[key] for key in ids])

# Whole-group sizing continues to cover any subdivisions created by face sizing.
for rule, names in zip(measures, resolved):
    if rule["kind"] == "labels":
        for original_name in rule["labels"]:
            if original_name in splits:
                regions = splits[original_name]
                if not groups[original_name][1].difference(*[ids for _, ids in regions]):
                    names.remove(original_name)
                names.extend(name for name, _ in regions)

doc.SaveAs(config["output"])
result = {"labels": resolved}
'''


def run_refinement_script(directory, config, program):
    exe, version = find_spaceclaim_for_mesh()
    script = directory / "attach_sizes.py"
    report = directory / "attach_sizes.json"
    base = cad.SPACECLAIM_SCRIPT.split("\ntry:\n    doc = Document.Open", 1)[0]
    config = json.dumps(dict(config, report=str(report)), ensure_ascii=True)
    body = base + "\ntry:\n" + "\n".join("    " + line for line in program.splitlines())
    body += "\nexcept:\n    result = {'error': traceback.format_exc()}\n"
    body += "with open(config['report'], 'w') as out:\n    json.dump(result, out, ensure_ascii=True)\n"
    script.write_text("import json\nconfig=json.loads(" + repr(config) + ")\n" +
                      body.replace("API_VERSION", version), encoding="ascii")
    args = f'"{exe}" /Headless=True /ExitAfterScript=True /Splash=False /RunScript="{script}"'
    with launch_owned(args, executable=str(exe), cwd=exe.parent, creationflags=FLAGS) as proc:
        try:
            code = proc.wait(timeout=180)
        except subprocess.TimeoutExpired:
            proc.kill()
            raise
        if code:
            raise subprocess.CalledProcessError(code, args)
    if not report.is_file():
        raise RuntimeError("SpaceClaim 未返回局部加密所需的几何数据。")
    result = json.loads(report.read_text(encoding="ascii"))
    if "error" in result:
        raise RuntimeError(result["error"])
    return result


def prepare_refinement(source, output, directory, rules):
    config = dict(source=str(source), output=str(output), rules=rules)
    return run_refinement_script(directory, config, PREPARE_REFINEMENT)["labels"]


def read_refinement_faces(source, directory):
    config = dict(source=str(source), snapshot=str(directory / "source.scdoc"))
    return run_refinement_script(directory, config, """
doc = Document.Open(config["source"], None)
result = read_faces(doc)
result["bodies"] = [
    {"name": body.Name, "faces": [face.Moniker.ToString() for face in body.Faces]}
    for body in doc.MainPart.Bodies
]
result["groups"] = dict(
    (group.Name, [member.Moniker.ToString() for member in group.Members])
    for group in doc.MainPart.Groups
)
""")


FLUENT_WORKER = r'''
import json
import time
import traceback
import cx
from pathlib import Path

def report(data):
    pending = Path("reply.tmp")
    pending.write_text(json.dumps(data, ensure_ascii=True), encoding="ascii")
    pending.replace("reply.json")

def task(name, arguments=None):
    item = workflow.TaskObject[name]
    if arguments is not None:
        item.Arguments.setState(arguments)
    if item.Execute() is False or item.State() not in ("Up-to-date", "Forced-up-to-date"):
        raise RuntimeError("Task failed: " + name + " " + repr(item.Errors()))
    print("[STEP] " + name + ": " + item.State(), flush=True)
    return item

def compound(name, child, arguments):
    item = workflow.TaskObject[name]
    item.Arguments.setState(arguments)
    item.AddChildToTask()
    item.InsertCompoundChildTask()
    return task(child)

def verify(item, expected):
    actual = item.Arguments.getState()
    print("[CONTROLS] " + repr(actual), flush=True)
    def compare(wanted, got, prefix=""):
        for key, value in wanted.items():
            if key not in got:
                raise RuntimeError("Control missing from Fluent state: " + prefix + key)
            observed = got[key]
            if isinstance(value, dict):
                compare(value, observed, prefix+key+".")
            elif isinstance(value, (float, int)) and not isinstance(value, bool):
                if abs(float(observed)-value)>max(1e-10, abs(value)*1e-7):
                    raise RuntimeError("Control mismatch: " + prefix+key+" " + repr(observed))
            elif isinstance(value, list):
                if sorted(observed) != sorted(value):
                    raise RuntimeError("Control mismatch: " + prefix+key+" " + repr(observed))
            elif isinstance(value, bool):
                truth = str(observed).lower() in ("true", "yes", "1")
                if truth != value:
                    raise RuntimeError("Control mismatch: " + prefix+key+" " + repr(observed))
            elif observed != value:
                raise RuntimeError("Control mismatch: " + prefix+key+" " + repr(observed))
    compare(expected, actual)

def tui(command):
    return cx.get("ti-menu-load-string")(command)

def write_mesh(filename):
    target = Path(filename)
    if target.exists():
        target.unlink()
    tui('/file/write-mesh "' + filename + '"')
    if not target.is_file() or target.stat().st_size == 0:
        raise RuntimeError("Fluent did not write " + filename)

def preview(filename):
    try:
        tui("/file/cff-files? no")
        write_mesh(filename)
        return filename
    except Exception as err:
        print("[PREVIEW] " + str(err), flush=True)
        return None
    finally:
        tui("/file/cff-files? yes")

def quality_marker(tag):
    # Scheme emits the delimiter through Fluent's console and transcript.
    return tui('(format #t "~%[' + tag + ']~%")')


def quality_report():
    quality_marker("CHECK-BEGIN")
    try:
        if tui("/mesh/check") is False:
            print("[CHECK-UNAVAILABLE]", flush=True)
    except Exception as err:
        print("[CHECK-UNAVAILABLE] " + str(err), flush=True)
    for tag, measure, low, high in (("ORTH", "Orthogonal Quality", 0, 0.25),
                                    ("SKEW", "Skewness", 0.9, 1)):
        quality_marker(tag + "-BEGIN")
        for command in (
            '(begin (display (tgapi-util-get-cell-quality-limits "*" "' + measure + '")) (newline))',
            '(tgapi-util-print-worst-quality-cell "*" "' + measure + '")',
            '(begin (display (tgapi-util-get-cell-mesh-distribution "*" "' + measure +
            '" 1 \'(' + str(low) + ' ' + str(high) + '))) (newline))',
        ):
            try:
                tui(command)
            except Exception as err:
                print("[QUALITY-UNAVAILABLE] " + str(err), flush=True)
        # Separate markers prevent a distribution result from being mistaken for limits.
        quality_marker(tag + "-HIST-BEGIN")
        try:
            tui('(begin (write (tgapi-util-get-cell-mesh-distribution "*" "' + measure +
                '" 100 \'(0 1))) (newline))')
        except Exception as err:
            print("[QUALITY-UNAVAILABLE] " + str(err), flush=True)
        quality_marker(tag + "-HIST-END")
    quality_marker("QUALITY-END")


def execute(request):
    action = request["action"]
    if action == "quality":
        if request.get("read_saved_mesh") and not tui('/file/read-mesh "candidate.msh.h5"'):
            raise RuntimeError("Cannot read saved candidate mesh")
        transcript = Path("quality-capture.trn")
        transcript.unlink(missing_ok=True)
        try:
            recording = tui('/file/start-transcript "' + transcript.name + '"') is not False
        except Exception as err:
            print("[QUALITY-TRANSCRIPT] " + str(err), flush=True)
            recording = False
        try:
            quality_report()
        finally:
            if recording:
                try:
                    recording = tui("/file/stop-transcript") is not False
                except Exception as err:
                    print("[QUALITY-TRANSCRIPT] " + str(err), flush=True)
                    recording = False
        return {"transcript": transcript.name if recording and transcript.is_file() else None}
    if action == "reset":
        if tui("/mesh/reset-mesh yes") is False:
            raise RuntimeError("Fluent failed to clear the previous mesh")
        return {}
    if action == "import":
        workflow.InitializeWorkflow(WorkflowType="Watertight Geometry")
        task("Import Geometry", {"FileName": "geometry.scdoc", "LengthUnit": request["unit"]})
        return {"preview": preview("geometry-preview.msh")}
    if action == "surface":
        if request["rules"]:
            for index, rule in enumerate(request["rules"], 1):
                name = "refinement-" + str(index)
                # CAD body labels include the input filename stem (geometry.scdoc).
                volume_rule = rule["kind"] in ("box", "body")
                labels = ["geometry-" + label for label in rule["labels"]] if volume_rule else rule["labels"]
                control = {
                    "AddChild": "yes", "BOIControlName": name,
                    "BOIExecution": "Body Of Influence" if volume_rule else "Face Size",
                    "BOIFaceLabelList": labels, "BOISize": rule["size"],
                    "BOIGrowthRate": rule["growth"],
                }
                child = compound("Add Local Sizing", name, control)
                verify(child, {k:v for k,v in control.items() if k not in ("AddChild", "BOIControlName")})
        else:
            task("Add Local Sizing", {"AddChild": "no"})
        controls = {"MinSize": request["min_size"], "MaxSize": request["max_size"],
                    "GrowthRate": request["growth"]}
        controls.update(request.get("surface_controls", {}))
        item = task("Generate the Surface Mesh", {"CFDSurfaceMeshControls": controls})
        verify(item, {"CFDSurfaceMeshControls": controls})
        return {"preview": preview("surface-preview.msh")}
    if action == "regions":
        description = workflow.TaskObject["Describe Geometry"]
        description.UpdateChildTasks(SetupTypeChanged=False)
        description.Arguments.setState({
            "SetupType": "The geometry consists of only fluid regions with no voids",
        })
        description.UpdateChildTasks(SetupTypeChanged=True)
        task("Describe Geometry")
        for name in ("Update Boundaries", "Update Regions"):
            item = task(name)
            print("[REGION-STATE] " + name + " " + repr(item.Arguments.getState()), flush=True)
        return {}
    if action in ("layers", "volume"):
        if action == "layers" or not request.get("layers_done"):
            if request["layers"]:
                bl = {"AddChild": "yes", "BLControlName": "wall-layers",
                      "NumberOfLayers": request["layers"], "Rate": request["rate"],
                      "OffsetMethodType": "smooth-transition", "TransitionRatio": request.get("transition", .272),
                      "Addin": "fluid-regions", "GrowOn": "only-walls"}
                child = compound("Add Boundary Layers", "wall-layers", bl)
                verify(child, {k:v for k,v in bl.items() if k not in ("AddChild", "BLControlName")})
            else:
                task("Add Boundary Layers", {"AddChild": "no"})
            if action == "layers":
                return {}
        args = {"VolumeFill": request["fill"], "Solver": "Fluent"}
        if request["fill"] in ("hexcore", "poly-hexcore"):
            settings = {"HexMinCellLength": request["hex_min_cell_length"],
                        "HexMaxCellLength": request["hex_max_cell_length"],
                        "BufferLayers": request["buffer_layers"], "PeelLayers": request["peel_layers"]}
        else:
            settings = {"TetMaxCellLength": request["hex_max_cell_length"], "TetGrowthRate": request["volume_growth"]}
        args["VolumeFillControls"] = settings
        if request["fill"] != "tetrahedral":
            args["ParallelMeshing"] = request["parallel"]
        item = task("Generate the Volume Mesh", args)
        verify(item, args)
        return {"preview": preview("volume-preview.msh")}
    if action == "save_bundle":
        # Called while the actual winning candidate's workflow is still live.
        tui("/file/cff-files? yes")
        write_mesh("volume.msh.h5")
        warning = []
        if Path("volume.wft").is_file():
            Path("volume.wft").unlink()
        if not Path("volume.wft").is_file():
            try:
                if workflow.SaveWorkflow(FilePath=str(Path("volume.wft").resolve())) is False:
                    raise RuntimeError("SaveWorkflow returned False")
            except Exception as err:
                warning.append("WFT: " + str(err))
        if not Path("volume.wft").is_file():
            warning.append("Native WFT not created")
        if not any(Path(n).is_dir() for n in ("volume_workflow_files", "volume.msh_workflow_files")):
            warning.append("Native workflow editing directory not created; enable Save task editing data with mesh file")
        return {"warnings": warning}
    if action == "save_mesh":
        write_mesh("volume.msh.h5")
        return {}
    raise ValueError("Unknown action " + action)

report({"ready": True})
job = Path("request.json")
while True:
    if not job.exists():
        time.sleep(0.12)
        continue
    request = json.loads(job.read_text(encoding="ascii"))
    job.unlink()
    if request["action"] == "quit":
        break
    try:
        result = execute(request)
        report({"ok": True, "data": result})
    except Exception:
        error = traceback.format_exc()
        print(error, flush=True)
        report({"ok": False, "error": error})
'''


def find_fluent():
    roots = [Path(os.environ["AWP_ROOT241"])] if os.environ.get("AWP_ROOT241") else []
    roots += [Path(r"D:\Program\ANSYS\v241")]
    roots += [Path(os.environ[key]) / "ANSYS Inc" / "v241" for key in ("ProgramFiles", "ProgramW6432") if os.environ.get(key)]
    roots += [Path(os.environ[var])/"ANSYS Inc"/"v241" for var in ("ProgramFiles","ProgramW6432") if os.environ.get(var)]
    roots += [Path(r"C:\Program Files\ANSYS Inc\v241"), Path(r"D:\Program Files\ANSYS Inc\v241")]
    for root in roots:
        exe = root / "fluent" / "ntbin" / "win64" / "fluent.exe"
        if exe.is_file():
            return exe
    raise FileNotFoundError("找不到 Fluent 2024 R1。请检查 AWP_ROOT241 或安装路径。")


_children = weakref.WeakSet()
_launch_lock = Lock()
_exiting = Event()
REPLY_RETRY_SECONDS = 10.0


def launch_owned(*args, **kwargs):
    with _launch_lock:
        if _exiting.is_set():
            raise RuntimeError("程序正在退出。")
        proc = subprocess.Popen(*args, **kwargs)
        _children.add(proc)
        return proc


def force_exit(parent, window=None):
    if not messagebox.askyesno("强制退出", "立即终止本程序及其启动的网格任务？当前轮可能丢失，报告可能不完整。",
                               parent=parent, default="no", icon="warning"):
        return
    _exiting.set()
    logger = getattr(window, "run_log", None)
    if logger:
        logger.warning("用户确认强制退出")
    with _launch_lock:
        children = list(_children)
    for proc in children:
        if proc.poll() is not None:
            continue
        try:
            if logger:
                logger.warning("终止子进程树 PID=%s", proc.pid)
            if os.name == "nt":
                subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                               creationflags=FLAGS, capture_output=True, timeout=5, check=True)
            else:
                proc.kill()
        except (OSError, subprocess.SubprocessError):
            if logger:
                logger.exception("进程树终止失败 PID=%s", proc.pid)
            try:
                if proc.poll() is None:
                    proc.kill()
            except OSError:
                if logger:
                    logger.exception("强制关闭失败 PID=%s", proc.pid)
    os._exit(1)


def create_result_folder(parent):
    deadline = time.monotonic() + 2
    while True:
        folder = Path(parent) / datetime.now().strftime("MeshOptimization_%Y%m%d_%H%M%S")
        try:
            folder.mkdir()
            return folder
        except FileExistsError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(.05)


class FluentSession:
    def __init__(self, log, processes=4):
        self.processes = int(processes)
        self.temp = TemporaryDirectory(prefix="fluent_mesh_")
        self.folder = Path(self.temp.name)
        self.process = None
        self.log = log
        self.reported_cells = None
        self.quality_lines = []
        self.quality_ready = Event()
        self.imported = False

    def alive(self):
        return self.process is not None and self.process.poll() is None

    def open(self, source):
        shutil.copyfile(source, self.folder / "geometry.scdoc")
        (self.folder / "worker.py").write_text(FLUENT_WORKER, encoding="ascii")
        command = "exec(compile(open('worker.py').read(), 'worker.py', 'exec'))"
        (self.folder / "job.jou").write_text(f"(%py-exec {json.dumps(command)})\n/exit yes\n", encoding="ascii")
        self.process = launch_owned(
            [str(find_fluent()), "3ddp", "-meshing", "-t"+str(self.processes), "-wait", "-i", "job.jou"],
            cwd=self.folder, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )

        self.log(f"Fluent PID={self.process.pid}，工作目录 {self.folder}\n")

        def copy_log():
            stream = self.process.stdout
            encoding = locale.getpreferredencoding(False)
            reporting = False
            with stream:
                for line in iter(stream.readline, b""):
                    match = re.search(rb"\b([\d,]+) cells were created\b", line)
                    if match:
                        self.reported_cells = int(match.group(1).replace(b",", b""))
                    decoded = line.decode(encoding, errors="replace")
                    if line.strip() == b"[CHECK-BEGIN]":
                        reporting = True
                    if reporting:
                        self.quality_lines.append(decoded)
                        if line.strip() == b"[QUALITY-END]":
                            reporting = False
                            self.quality_ready.set()
                    self.log(decoded)

        Thread(target=copy_log, daemon=True).start()
        if not self.wait_reply(180).get("ready"):
            raise RuntimeError("Fluent 启动后未进入网格工作流。")

    def import_geometry(self, source):
        if not self.alive():
            raise RuntimeError("Fluent 已退出，不能复用已结束的会话。")
        # All mesh/WT state is cleared before a new candidate; never append to the previous mesh.
        if self.imported:
            self.log(f"复用 Fluent PID={self.process.pid}，清除上一轮网格并重新初始化工作流。\n")
            self.perform("reset")
            self.imported = False
            for name in ("geometry-preview.msh","surface-preview.msh","volume-preview.msh",
                         "volume.msh.h5","volume.wft","quality-capture.trn"):
                (self.folder/name).unlink(missing_ok=True)
            # Native workflow editing output belongs to the previous candidate.
            # Limit cleanup to exact known paths in this session-owned temporary directory.
            root=self.folder.resolve()
            for name in ("volume_workflow_files","volume.msh_workflow_files"):
                target=self.folder/name
                if target.exists():
                    if target.resolve().parent!=root or target.is_symlink():
                        raise RuntimeError("临时工作流目录范围异常，拒绝清理。")
                    shutil.rmtree(target)
        geometry=self.folder/"geometry.scdoc"
        if not geometry.exists() or hashlib.sha256(geometry.read_bytes()).digest()!=hashlib.sha256(Path(source).read_bytes()).digest():
            shutil.copyfile(source,geometry)
        self.reported_cells=None
        self.quality_lines=[]
        self.quality_ready.clear()
        return self.perform("import",unit="m")

    def wait_reply(self, timeout):
        reply = self.folder / "reply.json"
        deadline = time.monotonic() + timeout
        retry_until = None
        attempts = 0
        data = None
        while time.monotonic() < deadline:
            operation = "读取" if data is None else "删除"
            try:
                if data is None:
                    data = json.loads(reply.read_text(encoding="ascii"))
                    if not isinstance(data, dict):
                        raise ValueError(f"Fluent 回执格式异常 {reply}")
                reply.unlink(missing_ok=True)
                if attempts:
                    self.log(f"回执处理恢复，重试 {attempts} 次\n")
                return data
            except FileNotFoundError:
                if retry_until is not None and time.monotonic() >= retry_until:
                    raise
            except PermissionError as exc:
                now = time.monotonic()
                if retry_until is None:
                    retry_until = min(deadline, now + REPLY_RETRY_SECONDS)
                remaining = retry_until - now
                if remaining <= 0:
                    self.log(f"回执{operation}重试超时，累计 {attempts} 次，{exc}\n")
                    raise
                attempts += 1
                if attempts == 1 or attempts % 10 == 0:
                    self.log(f"回执{operation}受阻，第 {attempts} 次重试，{exc}\n")
                time.sleep(min(.05 * attempts, .5, remaining))
                continue
            if self.process.poll() is not None:
                raise RuntimeError(f"Fluent 已退出（代码 {self.process.returncode}）。请查看下方日志。")
            time.sleep(.12)
        raise TimeoutError("等待 Fluent 超时，请查看日志。")

    def submit(self, action, **parameters):
        staged = self.folder / "request.tmp"
        staged.write_text(json.dumps(dict(action=action, **parameters)), encoding="ascii")
        staged.replace(self.folder / "request.json")

    def perform(self, action, **parameters):
        if action in ("volume", "quality"):
            if action == "volume":
                self.reported_cells = None
            self.quality_lines = []
            self.quality_ready.clear()
        self.submit(action, **parameters)
        response = self.wait_reply(3600)
        if not response.get("ok"):
            raise RuntimeError(response.get("error", "Fluent 任务失败。"))
        data = response["data"]
        if action == "import":
            self.imported = True
        elif action == "reset":
            self.imported = False
        if action in ("volume", "quality"):
            count = None
            if data.get("preview"):
                try:
                    with (self.folder / data["preview"]).open("rb") as mesh:
                        count = read_cell_count(mesh.read(65536))
                except OSError:
                    pass
            data["cells"] = count if count is not None else self.reported_cells
            if action == "quality":
                self.read_quality(data)
        return data

    def read_quality(self, data):
        raw = ""
        if data.get("transcript"):
            try:
                raw = (self.folder / data["transcript"]).read_text(
                    encoding=locale.getpreferredencoding(False), errors="replace"
                )
            except OSError as exc:
                self.log(f"读取 Fluent 质量记录失败：{exc}\n")
        report = parse_quality(raw)
        if not quality_values(dict(data, quality=report))["complete"] and self.quality_ready.wait(3):
            piped = "".join(self.quality_lines)
            piped_report = parse_quality(piped)
            if not raw or quality_values(dict(data, quality=piped_report))["complete"]:
                raw, report = piped, piped_report
        data["quality_raw"] = raw
        data["quality"] = report
        if not report.get("metrics"):
            self.log("Fluent 质量报告缺少可解析的指标，请查看 Fluent 控制台。\n")

    def close(self):
        if self.process is not None and self.process.poll() is None:
            try:
                self.submit("quit")
                self.process.wait(timeout=20)
            except (OSError, subprocess.TimeoutExpired):
                if os.name == "nt":
                    subprocess.run(["taskkill", "/PID", str(self.process.pid), "/T", "/F"],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20,
                                   creationflags=subprocess.CREATE_NO_WINDOW, check=False)
                else:
                    self.process.kill()
                self.process.wait(timeout=10)
        self.temp.cleanup()


def atomic_copy(source, destination):
    with NamedTemporaryFile(prefix=".fluent_", dir=destination.parent, delete=False) as stream:
        staged = Path(stream.name)
    try:
        shutil.copyfile(source, staged)
        staged.replace(destination)
    finally:
        staged.unlink(missing_ok=True)


MESH_SECTION = re.compile(rb"\((10|13)\s+\(([0-9a-fA-F\s]+)\)\s*\(([^()]*)\)\s*\)")
BINARY_SECTION = re.compile(rb"(?m)^\((2010|3010|2013)\s+\(([0-9a-fA-F \t]+)\)\s*\(")
ZONE_NAME = re.compile(rb"\((?:39|45)\s+\(\s*(\d+)\s+([\w-]+)\s+([^()\r\n]+?)\s*\)")
CELL_SUMMARY = re.compile(rb"(?m)^\(12\s*\(0\s+([0-9a-fA-F]+)\s+([0-9a-fA-F]+)\s+0\s*\)\s*\)")


def read_cell_count(header):
    """Read the global volume-cell range from a Fluent legacy mesh header."""
    match = CELL_SUMMARY.search(header)
    if not match:
        return None
    first, last = (int(value, 16) for value in match.groups())
    return last - first + 1 if 0 < first <= last else None


NUMBER = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?"


def parse_quality(report):
    blocks = re.split(r"(?m)^[ \t]*\[(?:(?:CHECK|ORTH|SKEW)-BEGIN|QUALITY-END)\][ \t]*\r?$", report)
    if len(blocks) != 5:
        return {"check": "未取得完整报告，请查看 Fluent 日志。", "metrics": {}}
    _, check, ortho, skew, _ = blocks
    volume = re.search(r"minimum volume:\s*(" + NUMBER + ")", check, re.IGNORECASE)
    minimum = float(volume[1]) if volume else None
    if (minimum is not None and minimum <= 0 or
            re.search(r"(?im)^\s*(?:Error|Warning)\b|\b(?:found|detected)\s+[1-9]\d*\s+(?:invalid|isolated|negative)|\b[1-9]\d*\s+(?:invalid|isolated|negative)[ -](?:cell|node|face|volume)", check)):
        status = "发现异常，请查看 Fluent 日志。"
    elif "[CHECK-UNAVAILABLE]" in check or minimum is None or not re.search(r"\bDone\.", check):
        status = "未取得完整检查结果，请查看 Fluent 日志。"
    else:
        status = "基础检查完成，日志未报告异常。"
    metrics = {}
    for key, block in (("orth", ortho), ("skew", skew)):
        limits = re.search(r"(?m)^\((\d+)\s+(" + NUMBER + r")\s+(" + NUMBER +
                           r")\s+(" + NUMBER + r")(?:\s+\d+\s+\d+)?\)[ \t]*$", block)
        worst = re.search(r"Worst Quality Cell \(([^)]+)\).*?cell zone \(([^)]+)\) at location:\s*\(\((" +
                          NUMBER + r")\s+(" + NUMBER + r")\s+(" + NUMBER + r")\)\)", block)
        threshold_block = block.split(f"[{key.upper()}-HIST-BEGIN]", 1)[0]
        count = re.search(r"(?m)^\((\d+)(?:[ \t]+\([^\n]+\))?\)[ \t]*(?:\r?$)", threshold_block)
        if limits:
            metrics[key] = dict(total=int(limits[1]), minimum=float(limits[2]),
                                maximum=float(limits[3]), average=float(limits[4]),
                                poor=int(count[1]) if count else None,
                                worst=(worst[1], worst[2], tuple(float(value) for value in worst.groups()[2:]))
                                if worst else None)
    result = dict(check=status, volume=minimum, metrics=metrics)
    result["check_state"] = ("clean" if status.startswith("基础检查完成") else
                             "invalid" if status.startswith("发现异常") else "unknown")
    for key, tag, block in (("orth", "ORTH", ortho), ("skew", "SKEW", skew)):
        if key in metrics:
            part = re.search(r"\[" + tag + r"-HIST-BEGIN\](.*?)\[" + tag + r"-HIST-END\]", block, re.S)
            metric = metrics[key]
            hist = parse_histogram(part.group(1), metric["total"], descending=(key == "orth"),
                                   minimum=metric["minimum"], maximum=metric["maximum"]) if part else None
            if hist is not None:
                midpoint = sum((i+.5)*count/100 for i,count in enumerate(hist))/sum(hist)
                nonempty = [i for i,count in enumerate(hist) if count]
                # Every actual value lies in its bin; the true mean can differ from the midpoint by at most 0.005.
                if (abs(midpoint-metric["average"]) > .005001 or
                    not nonempty or metric["minimum"] < nonempty[0]/100-1e-7 or
                    metric["minimum"] > (nonempty[0]+1)/100+1e-7 or
                    metric["maximum"] < nonempty[-1]/100-1e-7 or
                    metric["maximum"] > (nonempty[-1]+1)/100+1e-7):
                    hist = None
            metrics[key]["histogram"] = hist
            if hist is not None:
                metrics[key]["quantile_bounds"] = histogram_quantile(hist, .05 if key == "orth" else .95)
    return result


def load_preview(path, include_interior=False):
    """读取本机 Fluent 导出的传统网格，剖面模式同时保留内部面。"""
    data = path.read_bytes()
    nodes, faces, zones, cad_faces, cad_zones = {}, [], [], [], []
    binary = b"face-based grid (binary)" in data[:1024]
    sections = BINARY_SECTION.finditer(data) if binary else MESH_SECTION.finditer(data)
    for match in sections:
        kind, header = match.groups()[:2]
        zone, first, last, boundary_type, element_type = map(lambda token: int(token, 16), header.split())
        if not include_interior and kind.endswith(b"13") and boundary_type == 2:
            continue
        if binary:
            end = data.find(b")\nEnd of Binary Section", match.end())
            if end < 0:
                raise ValueError("网格预览缺少二进制段结束标记。")
            raw = memoryview(data)[match.end():end]
        else:
            raw = match.group(3)
        if kind.endswith(b"10"):
            if binary:
                points = np.frombuffer(raw, dtype="<f8" if kind == b"3010" else "<f4").reshape(-1, 3)
            else:
                points = np.fromstring(raw.decode("ascii"), sep=" ").reshape(-1, 3)
            if len(points) != last - first + 1:
                raise ValueError("网格预览的节点数不一致。")
            nodes.update(zip(range(first, last + 1), points))
        else:
            if binary and element_type in (2, 3, 4):
                rows = np.frombuffer(raw, dtype="<i4").reshape(-1, element_type + 2)
                if not include_interior:
                    rows = rows[(rows[:, -2:] == 0).any(axis=1)]
                target, target_zones = (cad_faces, cad_zones) if boundary_type == 40 else (faces, zones)
                if element_type >= 3:
                    target.extend(map(tuple, rows[:, :-2]))
                    target_zones.extend([zone] * len(rows))
                continue
            number = iter(np.frombuffer(raw, dtype="<i4").tolist()) if binary else (int(n, 16) for n in raw.split())
            for _ in range(last - first + 1):
                width = element_type if element_type in (2, 3, 4) else next(number)
                polygon = tuple(next(number) for _ in range(width))
                left, right = next(number), next(number)
                if width >= 3 and (include_interior or not (left and right)):
                    if boundary_type == 40:
                        cad_faces.append(polygon)
                        cad_zones.append(zone)
                    else:
                        faces.append(polygon)
                        zones.append(zone)
    if not faces:
        faces, zones = cad_faces, cad_zones
    if not faces:
        raise ValueError("未解析到边界面。")
    if len(faces) > 100000 and not include_interior:
        # Large models remain visible: uniformly sample only the display faces, not the mesh itself.
        sample = np.linspace(0, len(faces)-1, 100000, dtype=np.int64)
        faces = [faces[i] for i in sample]; zones = [zones[i] for i in sample]
    node_ids = {value: key for key, value in enumerate(nodes)}
    width = max(map(len, faces))
    indices = np.array([[node_ids[value] for value in face + (face[-1],) * (width - len(face))]
                        for face in faces], dtype=np.int32)
    names = {int(number): (kind.decode("ascii"), label.decode("utf-8", "replace").strip('" '))
             for number, kind, label in ZONE_NAME.findall(data)}
    return np.array(list(nodes.values())), indices, np.asarray(zones), names


def section_lines(points, faces, axis, position):
    """Intersect native mesh polygons with a plane to draw the cell outlines."""
    heights = points[faces, axis]
    crossing = (heights.min(axis=1) < position) & (heights.max(axis=1) >= position)
    polygons = faces[crossing]
    heights = heights[crossing]
    next_heights = np.roll(heights, -1, axis=1)
    rows, edges = np.nonzero((heights < position) != (next_heights < position))
    first = polygons[rows, edges]
    second = polygons[rows, (edges + 1) % polygons.shape[1]]
    fraction = (position - points[first, axis]) / (points[second, axis] - points[first, axis])
    intersections = points[first] + fraction[:, None] * (points[second] - points[first])
    # Convex mesh faces produce one segment. Sort any extra crossings along
    # the dominant direction of their intersection before pairing endpoints.
    counts = np.bincount(rows, minlength=len(polygons))
    offsets = np.r_[0, np.cumsum(counts)]
    for row in np.flatnonzero(counts > 2):
        group = intersections[offsets[row]:offsets[row+1]]
        direction = np.ptp(group, axis=0).argmax()
        group[:] = group[np.argsort(group[:, direction])]
    return np.delete(intersections.reshape(-1, 2, 3), axis, axis=2)


class SectionDialog:
    def __init__(self, parent, path, boxes, location=None):
        self.window = tk.Toplevel(parent)
        self.window.title("体网格剖面")
        self.window.geometry("1020x610")
        self.window.transient(parent)
        self.boxes = boxes
        self.location = location
        self.result = Queue()
        self.pending = None
        self.poll_ticket = None
        self.mesh = None
        self.zoom = 1.0
        self.pan = np.zeros(2)
        self.axis = tk.StringVar(value="Z")
        self.position = tk.DoubleVar(value=0)
        self.note = tk.StringVar(value="正在读取体网格和内部面…")
        bar = ttk.Frame(self.window, padding=8)
        bar.pack(fill="x")
        ttk.Label(bar, text="剖面法向").pack(side="left")
        axis = ttk.Combobox(bar, textvariable=self.axis, values=("X", "Y", "Z"), state="readonly", width=4)
        axis.pack(side="left", padx=6)
        axis.bind("<<ComboboxSelected>>", lambda _event: self.reset_plane())
        self.scale = ttk.Scale(bar, variable=self.position, command=self.schedule)
        self.scale.pack(side="left", expand=True, fill="x", padx=6)
        self.coordinate = ttk.Entry(bar, width=12)
        self.coordinate.pack(side="left", padx=(4, 2))
        self.coordinate.bind("<Return>", self.set_position)
        ttk.Label(bar, text="mm").pack(side="left")
        ttk.Button(bar, text="重置视图", command=self.reset_view).pack(side="left", padx=6)
        self.canvas = tk.Canvas(self.window, background="#edf3f9", highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind("<Configure>", self.schedule)
        self.canvas.bind("<MouseWheel>", self.wheel)
        self.canvas.bind("<Button-1>", self.press)
        self.canvas.bind("<B1-Motion>", self.drag)
        ttk.Label(self.window, textvariable=self.note, padding=8).pack(fill="x")
        self.window.protocol("WM_DELETE_WINDOW", self.close)
        Thread(target=self.read, args=(path,), daemon=True).start()
        self.poll_ticket = self.window.after(90, self.poll)

    def close(self):
        for scheduled in (self.pending, self.poll_ticket):
            if scheduled is not None:
                self.window.after_cancel(scheduled)
        self.window.destroy()

    def read(self, path):
        try:
            points, faces, _, _ = load_preview(path, include_interior=True)
            self.result.put((points, faces))
        except Exception as error:
            self.result.put(error)

    def poll(self):
        self.poll_ticket = None
        try:
            result = self.result.get_nowait()
        except Empty:
            self.poll_ticket = self.window.after(90, self.poll)
            return
        if isinstance(result, Exception):
            self.note.set(f"无法读取网格剖面  {result}")
            return
        self.mesh = result
        self.bounds = np.array([result[0].min(axis=0), result[0].max(axis=0)])
        self.reset_plane()

    def reset_plane(self):
        if self.mesh is None:
            return
        axis = "XYZ".index(self.axis.get())
        limits = self.bounds[:, axis] * 1000
        self.scale.configure(from_=limits[0], to=limits[1])
        self.position.set(limits.mean() if self.location is None else self.location[axis] * 1000)
        self.reset_view()

    def set_position(self, _event):
        if self.mesh is None:
            return
        try:
            position = float(self.coordinate.get())
            if not float(self.scale["from"]) <= position <= float(self.scale["to"]):
                raise ValueError
        except ValueError:
            self.note.set("剖面位置应位于滑块给出的模型坐标范围内。")
            return
        self.position.set(position)
        self.schedule()

    def reset_view(self):
        self.zoom = 1.0
        self.pan[:] = 0
        self.schedule()

    def wheel(self, event):
        self.zoom = min(80, max(.25, self.zoom * 1.2 ** (event.delta / 120)))
        self.schedule()

    def press(self, event):
        self.origin = np.array([event.x, event.y])

    def drag(self, event):
        position = np.array([event.x, event.y])
        self.pan += position - self.origin
        self.origin = position
        self.schedule()

    def schedule(self, _event=None):
        if self.mesh is not None and self.pending is None:
            self.pending = self.window.after(70, self.draw)

    def draw(self):
        self.pending = None
        axis = "XYZ".index(self.axis.get())
        limits = np.delete(self.bounds, axis, axis=1)
        position = self.position.get() * .001
        if getattr(self, "slice_key", None) != (axis, position):
            self.lines = section_lines(*self.mesh, axis, position)
            self.slice_key = axis, position
        w, h = self.canvas.winfo_width(), self.canvas.winfo_height()
        scale = self.zoom * min(np.array([max(w-40, 1), max(h-40, 1)]) / np.maximum(np.ptp(limits, axis=0), 1e-12))
        origin = limits.mean(axis=0)

        def project(points):
            return (points - origin) * (scale, -scale) + np.array([w/2, h/2]) + self.pan

        image = Image.new("RGB", (w, h), "#edf3f9")
        draw = ImageDraw.Draw(image)
        lines = project(self.lines)
        visible = ((lines.max(axis=1) >= 0) & (lines.min(axis=1) <= (w, h))).all(axis=1)
        for segment in lines[visible].reshape(-1, 4).tolist():
            draw.line(tuple(segment), fill="#35596f")
        for low, high in self.boxes:
            if low[axis] <= position <= high[axis]:
                pixels = project(np.delete(np.array([low, high]), axis, axis=1))
                a, b = pixels.min(axis=0), pixels.max(axis=0)
                draw.rectangle((*a, *b), outline="#b35221", width=2)
        if self.location is not None and abs(self.location[axis] - position) < 1e-8:
            x, y = project(np.delete(self.location, axis))
            draw.ellipse((x-6, y-6, x+6, y+6), fill="#be252d", outline="white", width=2)
        self.picture = ImageTk.PhotoImage(image, master=self.canvas)
        self.canvas.delete("all")
        self.canvas.create_image(0, 0, anchor="nw", image=self.picture)
        self.coordinate.delete(0, "end")
        self.coordinate.insert(0, f"{position*1000:.9g}")
        self.note.set(f"{self.axis.get()} = {position*1000:.5g} mm · {len(lines):,} 条截面网格边"
                      " · 拖动平移，滚轮缩放 · 橙框为加密范围")


class ViewNavigation:
    """Screen-space camera shared by the CAD picker and mesh previews."""
    def navigation_setup(self):
        self.drag_origin=None
        self.nav_dragged=False
        self.nav_pan=False
        self.nav_button=None
        self.focus_point=np.zeros(3)
        self.pan=np.zeros(2)
        self.zoom=1.
        self.orientation=self.default_orientation()

    @staticmethod
    def default_orientation():
        ca,sa,cb,sb=math.cos(-.30),math.sin(-.30),math.cos(.45),math.sin(.45)
        return np.array([[ca,sa*sb,sa*cb],[0,cb,-sb],[-sa,ca*sb,ca*cb]])

    def nav_bounds(self):
        return self.winfo_width(),self.winfo_height()

    def base_scale(self):
        return .85*max(1,min(self.nav_bounds()))/self.span

    def project(self, view):
        return view[..., :2]*(self.base_scale()*self.zoom)*np.array([1.,-1.])+np.asarray(self.nav_bounds())/2+self.pan

    def transform(self, points):
        return (points-self.focus_point)@self.orientation.T

    def fit_points(self, points):
        if points is None or len(points)==0:
            return
        points=np.asarray(points).reshape(-1,3)
        view=points@self.orientation.T
        lo,hi=view.min(axis=0),view.max(axis=0)
        self.focus_point=((lo+hi)*.5)@self.orientation
        self.pan[:]=0.
        room=np.maximum(1.,np.asarray(self.nav_bounds())-68.)
        needed=float(np.min(room/np.maximum(hi[:2]-lo[:2],self.span*1e-7)))/self.base_scale()
        self.zoom=min(250.,max(.08,needed))
        self.nav_redraw()

    def reset_orientation(self):
        self.orientation=self.default_orientation()
        self.focus_point[:]=0.
        self.pan[:]=0.
        self.zoom=1.
        self.nav_redraw()

    def nav_press(self,event,button=1):
        self.drag_origin=(event.x,event.y)
        self.nav_dragged=False
        self.nav_pan=button==2 or bool(event.state&0x0004)
        self.nav_button=button
        if self.nav_pan and button==2:
            self.configure(cursor="fleur")

    def nav_motion(self,event,button=1):
        if self.drag_origin is None or button!=self.nav_button:
            return
        x,y=self.drag_origin
        dx,dy=event.x-x,event.y-y
        if not self.nav_dragged and dx*dx+dy*dy<9:
            return
        self.nav_dragged=True
        self.drag_origin=(event.x,event.y)
        precision=.32 if event.state&0x0001 else 1.
        if self.nav_pan:
            self.configure(cursor="fleur")
            self.pan+=np.array([dx,dy])*precision
        else:
            # Increment about current screen axes; no Euler-angle poles or axis flips.
            rate=math.pi/max(360.,min(self.nav_bounds())*1.25)*precision
            a,b=dx*rate,dy*rate
            ca,sa,cb,sb=math.cos(a),math.sin(a),math.cos(b),math.sin(b)
            ry=np.array([[ca,0,sa],[0,1,0],[-sa,0,ca]])
            rx=np.array([[1,0,0],[0,cb,-sb],[0,sb,cb]])
            self.orientation=rx@ry@self.orientation
        self.nav_redraw()

    def nav_end(self,event,button=1):
        if self.drag_origin is None or button!=self.nav_button:
            return False,False
        was_click,ctrl=not self.nav_dragged,self.nav_pan and button==1
        self.drag_origin=None
        self.nav_button=None
        self.nav_dragged=False
        self.configure(cursor="")
        self.nav_redraw()
        return was_click,ctrl

    def wheel(self,event):
        center=np.asarray(self.nav_bounds())/2
        pointer=np.array([event.x,event.y])
        previous=self.zoom
        rate=1.035 if event.state&0x0001 else 1.15
        self.zoom=min(250.,max(.08,previous*rate**(event.delta/120.)))
        self.pan[:]=(pointer-center)+(self.pan-(pointer-center))*(self.zoom/previous)
        self.nav_redraw()
        return "break"

    def bind_middle_pan(self):
        self.bind("<ButtonPress-2>",lambda e:self.nav_press(e,2))
        self.bind("<B2-Motion>",lambda e:self.nav_motion(e,2))
        self.bind("<ButtonRelease-2>",lambda e:self.nav_end(e,2))



class MeshView(ViewNavigation,tk.Canvas):
    def __init__(self, parent):
        super().__init__(parent, background="#e7edf4", highlightthickness=0)
        self.scene = None
        self.picture = None
        self.item = self.create_image(0, 0, anchor="nw")
        self.navigation_setup()
        self.pending = None
        self.boxes = []
        self.bind("<Configure>", self.schedule)
        self.bind("<ButtonPress-1>", self.nav_press)
        self.bind("<B1-Motion>", self.nav_motion)
        self.bind("<ButtonRelease-1>", self.nav_end)
        self.bind("<MouseWheel>", self.wheel)
        self.bind_middle_pan()

    def set_scene(self, scene, draw_edges):
        points, faces, zones, _ = scene
        points = points[np.unique(faces)]
        full_points = scene[0]
        low, high = points.min(axis=0), points.max(axis=0)
        self.center = (low + high) / 2
        self.bounds = low, high
        self.scene = (full_points - self.center, faces, zones)
        self.span = max(np.linalg.norm(high - low), 1e-12)
        self.edges = draw_edges
        self.schedule()

    def nav_redraw(self):
        self.schedule()

    def destroy(self):
        if self.pending is not None:
            self.after_cancel(self.pending)
            self.pending=None
        super().destroy()

    def clear(self):
        self.scene = None
        self.itemconfigure(self.item, image="")
        self.picture = None

    def schedule(self, _event=None):
        if self.pending is None:
            self.pending = self.after(22, self.draw)

    def draw(self):
        self.pending = None
        if not self.scene:
            return
        points, faces, zones = self.scene
        w, h = self.winfo_width(), self.winfo_height()
        if w<2 or h<2:
            return
        view=self.transform(points)
        xy=np.rint(self.project(view)).astype(np.int32)
        polygons = xy[faces]
        low, high = polygons.min(axis=1), polygons.max(axis=1)
        onscreen = np.flatnonzero((high[:, 0] >= 0) & (high[:, 1] >= 0) & (low[:, 0] < w) & (low[:, 1] < h))
        order = onscreen[np.argsort(view[faces[onscreen], 2].mean(axis=1))]
        image = Image.new("RGB", (w, h), "#e7edf4")
        draw = ImageDraw.Draw(image)
        colors = ("#9ab8ca", "#74bac2", "#bcab81", "#91b9a0", "#a9adc8")
        outlines = "#405d73" if self.edges and not self.nav_dragged else None
        for vertices, zone in zip(polygons[order].reshape(len(order), faces.shape[1]*2).tolist(), zones[order]):
            draw.polygon(vertices, fill=colors[zone % len(colors)], outline=outlines)
        for low, high in self.boxes:
            corners = np.array([[high[i] if mask & (1 << i) else low[i] for i in range(3)] for mask in range(8)])
            xy_box=self.project(self.transform(corners-self.center))
            for start in range(8):
                for i in range(3):
                    end = start ^ (1 << i)
                    if start < end:
                        draw.line(tuple(xy_box[start]) + tuple(xy_box[end]), fill="#b04c28", width=2)
        self.picture = ImageTk.PhotoImage(image, master=self)
        self.itemconfigure(self.item, image=self.picture)


class RefinementView(ViewNavigation,cad.ModelView):
    def __init__(self,parent,faces,select):
        points=[np.asarray(face["points"]) for face in faces]
        low=np.min([p.min(axis=0) for p in points],axis=0)
        high=np.max([p.max(axis=0) for p in points],axis=0)
        self.model_center=(low+high)/2
        self.box=None
        self.box_visible=True
        self.view_cache=None
        self.navigation_setup()
        super().__init__(parent,faces,select)
        self.bind_middle_pan()

    def nav_redraw(self):
        self.schedule_draw()

    def reset(self):
        self.reset_orientation()
        if min(self.nav_bounds())>10:
            self.fit_points(self.xyz)

    def fit_selected(self):
        if self.selected:
            mask=np.isin(self.numbers,tuple(self.selected))
            self.fit_points(self.xyz[mask])

    def press(self,event):
        self.nav_press(event)

    def drag(self,event):
        self.nav_motion(event)

    def release(self,event):
        click,multi=self.nav_end(event)
        if click:
            number=self.face_at(event.x,event.y)
            if number is not None:
                self.select(number,multi)

    def draw_box(self):
        self.delete("influence")
        if self.box is None or not self.box_visible:
            return
        lo,hi=self.box
        corners=np.array([[hi[axis] if i & (1<<axis) else lo[axis] for axis in range(3)] for i in range(8)])
        xy=self.project(self.transform(corners-self.model_center))
        for i in range(8):
            for j in (1,2,4):
                if not i&j:
                    self.create_line(*xy[i],*xy[i|j],fill="#b25530",width=1.6,
                                     dash=(4,2),tags="influence")
        self.tag_raise("face_label")

    def draw(self):
        self.pending = None
        self.delete("face_label")
        w, h = self.winfo_width(), self.winfo_height()
        if w<2 or h<2:
            return
        key=(self.orientation.tobytes(),self.focus_point.tobytes())
        if self.view_cache is None or key!=self.view_cache[0]:
            view=self.transform(self.xyz)
            light=.72+.28*np.abs((self.normals@self.orientation.T)[:,2])
            self.view_cache=(key,view,light)
        _,view,light=self.view_cache
        pixels=self.project(view)
        selected = np.isin(self.numbers, tuple(self.selected))
        bases = np.where(selected[:, None], (39, 157, 174), (133, 158, 183))
        colors = (bases * light[:, None]).astype(np.uint8)
        low, high = pixels.min(axis=1), pixels.max(axis=1)
        visible = (high[:, 0] >= 0) & (high[:, 1] >= 0) & (low[:, 0] < w) & (low[:, 1] < h)
        if self.isolated and self.selected:
            visible &= selected
        order = np.flatnonzero(visible)
        depth = view[..., 2].mean(axis=1)
        order = order[np.argsort(depth[order])]
        coords = np.rint(pixels[order]).astype(np.int32).reshape(-1, 6).tolist()
        colors = colors[order].tolist()
        faces = (self.numbers[order] + 1).tolist()
        preview = Image.new("RGB", (w, h), "#e7edf4")
        paint = ImageDraw.Draw(preview)
        # Keep one Tk image instead of hundreds of canvas objects per part.
        for triangle, color in zip(coords, colors):
            paint.polygon(triangle, fill=tuple(color))
        self.preview_image = ImageTk.PhotoImage(preview, master=self)
        self.itemconfigure(self.image_item, image=self.preview_image)
        self.labels = []
        self.face_mask = None
        if not self.nav_dragged:
            self.face_mask = Image.new("I", (w, h))
            pick = ImageDraw.Draw(self.face_mask)
            for triangle, face in zip(coords, faces):
                pick.polygon(triangle, fill=face)
            self.draw_labels(pixels, visible, w, h)
        self.draw_box()



class ProjectedBoxDialog:
    def __init__(self, parent, faces, add_box):
        self.window = tk.Toplevel(parent)
        self.window.title("在投影视图中框选体积加密区域")
        self.window.geometry("960x560")
        self.window.transient(parent)
        self.window.grab_set()
        self.geometry = np.concatenate([np.asarray(face["points"])[face["facets"]] for face in faces])
        self.low = self.geometry.min(axis=(0, 1))
        self.high = self.geometry.max(axis=(0, 1))
        self.center = (self.low + self.high) / 2
        self.box = None
        self.axis = tk.StringVar(value="Z")
        self.depth = tk.StringVar()
        self.thickness = tk.StringVar()
        self.note = tk.StringVar()
        self.ready = False
        bar = ttk.Frame(self.window, padding=8)
        bar.pack(fill="x")
        ttk.Label(bar, text="投影法向").pack(side="left")
        selector = ttk.Combobox(bar, values=("X", "Y", "Z"), textvariable=self.axis, width=4, state="readonly")
        selector.pack(side="left", padx=4)
        selector.bind("<<ComboboxSelected>>", lambda _event: self.reset_projection())
        for label, value in (("深度中心（mm）", self.depth), ("加密厚度（mm）", self.thickness)):
            ttk.Label(bar, text=label).pack(side="left", padx=(12, 4))
            ttk.Entry(bar, textvariable=value, width=11).pack(side="left")
            value.trace_add("write", self.draw_box)

        def close():
            self.window.destroy()
            parent.grab_set()

        def apply():
            bounds = self.bounds()
            if bounds is not None and add_box(*bounds):
                close()

        self.button = ttk.Button(bar, text="添加此加密盒", command=apply)
        self.button.pack(side="right")
        self.canvas = tk.Canvas(self.window, background="#e7edf4", highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)
        self.image = self.canvas.create_image(0, 0, anchor="nw")
        self.canvas.bind("<Configure>", self.draw_geometry)
        self.canvas.bind("<Button-1>", self.press)
        self.canvas.bind("<B1-Motion>", self.drag)
        self.canvas.bind("<ButtonRelease-1>", self.drag)
        ttk.Label(self.window, textvariable=self.note, padding=8).pack(fill="x")
        self.window.protocol("WM_DELETE_WINDOW", close)
        self.reset_projection()

    def reset_projection(self):
        self.ready = False
        axis = "XYZ".index(self.axis.get())
        depth = self.center[axis]
        thickness = max(self.high[axis] - self.low[axis], .001)
        if self.box is not None:
            low, high = self.box
            depth = (low[axis] + high[axis]) / 2
            thickness = high[axis] - low[axis]
        self.depth.set(f"{depth*1000:.8g}")
        self.thickness.set(f"{thickness*1000:.8g}")
        self.draw_geometry()

    def draw_geometry(self, _event=None):
        self.normal = "XYZ".index(self.axis.get())
        self.axes = [axis for axis in range(3) if axis != self.normal]
        w, h = self.canvas.winfo_width(), self.canvas.winfo_height()
        span = np.maximum((self.high - self.low)[self.axes], 1e-12)
        scale = min(np.array([max(w-90, 1), max(h-90, 1)]) / span)
        self.scale = np.array([scale, -scale])
        self.origin = np.array([w/2, h/2])
        self.center_2d = self.center[self.axes]
        polygons = (self.geometry[:, :, self.axes] - self.center_2d) * self.scale + self.origin
        image = Image.new("RGB", (w, h), "#e7edf4")
        draw = ImageDraw.Draw(image)
        for polygon in polygons.reshape(-1, 6).tolist():
            draw.polygon(polygon, fill="#9ab8ca")
        self.picture = ImageTk.PhotoImage(image, master=self.canvas)
        self.canvas.itemconfigure(self.image, image=self.picture)
        self.ready = True
        self.draw_box()

    def bounds(self):
        if self.box is None:
            return None
        low, high = self.box[0].copy(), self.box[1].copy()
        try:
            center, thickness = float(self.depth.get()) * .001, float(self.thickness.get()) * .001
            if not math.isfinite(center) or not 0 < thickness < math.inf:
                return None
        except ValueError:
            return None
        low[self.normal], high[self.normal] = center - thickness/2, center + thickness/2
        if (high - low <= 1e-12).any():
            return None
        return low, high

    def draw_box(self, *_args):
        if not self.ready:
            return
        self.canvas.delete("draft")
        bounds = self.bounds()
        self.button.configure(state="normal" if bounds is not None else "disabled")
        horizontal, vertical = ["XYZ"[axis] for axis in self.axes]
        self.note.set(f"横向 {horizontal}，纵向 {vertical}。拖出矩形，再按需调整深度中心和厚度。")
        if bounds is None:
            return
        low, high = bounds
        self.box = bounds
        pixels = (np.array([low, high])[:, self.axes] - self.center_2d) * self.scale + self.origin
        self.canvas.create_rectangle(*pixels.ravel(), outline="#b35221", fill="#f6ab63",
                                     stipple="gray25", width=2, tags="draft")
        dimensions = " × ".join(f"{v*1000:.3g}" for v in high-low)
        self.note.set(self.note.get() + f"  盒尺寸（mm） {dimensions}")

    def press(self, event):
        self.start = np.array([event.x, event.y])

    def drag(self, event):
        points = (np.array([self.start, [event.x, event.y]]) - self.origin) / self.scale + self.center_2d
        low, high = (self.low.copy(), self.high.copy()) if self.box is None else self.box
        low[self.axes], high[self.axes] = points.min(axis=0), points.max(axis=0)
        self.box = low, high
        self.draw_box()


def offset_box_from_faces(points, offsets_mm):
    """各轴负向/正向偏移，点和角点用 m，偏移用 mm；负值表示向内收。"""
    try:
        offsets = np.asarray([
            float(str(value).strip().replace("−", "-").replace("－", "-"))
            for value in offsets_mm
        ], dtype=float).reshape(3, 2)
    except (TypeError, ValueError):
        raise ValueError("偏移量须为数字：正数外扩，0 不变，负数内收。") from None
    if not np.isfinite(offsets).all():
        raise ValueError("偏移量须为有限数字，不能填 NaN 或无穷大。")
    points = np.asarray(points, dtype=float)
    low = points.min(axis=0) - offsets[:, 0] * .001
    high = points.max(axis=0) + offsets[:, 1] * .001
    collapsed = "、".join(axis for axis, span in zip("XYZ", high - low) if span <= 1e-12)
    if collapsed:
        raise ValueError(f"{collapsed} 方向的盒尺寸不大于零，请减少内收量。")
    return low, high


class RefinementDialog:
    def __init__(self, app):
        self.app = app
        self.window = tk.Toplevel(app.root)
        self.window.title("局部加密规则")
        self.window.transient(app.root)
        self.window.grab_set()
        self.rules = list(app.rules)
        self.cad_faces = None
        self.cad_bodies = []
        _vu_title(self.window, "局部加密规则", "在模型上选面，再外扩成体积加密盒", "01 / 02")
        panel = ttk.Frame(self.window, padding=(10,3,10,8))
        panel.pack(fill="both", expand=True)
        self.variables = {key: tk.StringVar(master=self.window,value=value) for key,value in (
            ("numbers",""),("low",""),("high",""),("size","0.5"),("growth","1.2"),("padding","2"),
        )}
        card = ttk.LabelFrame(panel, text="已添加的加密盒", padding=(9,6))
        card.pack(fill="both", expand=True)
        self.next_boi = tk.StringVar(master=self.window)
        ttk.Label(card, textvariable=self.next_boi, style="VUCard.TLabel").pack(anchor="w", pady=(0,5))
        view = ttk.Frame(card,style="VUCard.TFrame")
        view.pack(fill="both",expand=True)
        self.table = tk.Listbox(view,height=5,width=67,selectmode="extended",exportselection=False)
        scroll = ttk.Scrollbar(view,orient="vertical",command=self.table.yview)
        self.table.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right",fill="y")
        self.table.pack(side="left",fill="both",expand=True)
        ttk.Button(card,text="移除所选规则",command=self.remove).pack(anchor="e",pady=(5,0))
        actions = ttk.Frame(panel)
        actions.pack(fill="x",pady=(7,0))
        self.pick_box_button = ttk.Button(actions,text="图上选面并预览加密盒…",style="VUPrimary.TButton",
            command=lambda:self.read_faces(lambda:self.pick_ready(box_mode=True)))
        self.pick_box_button.pack(side="left")
        ttk.Button(actions,text="应用规则",command=self.commit).pack(side="right")
        self.refresh()

    def refresh(self):
        self.table.delete(0, "end")
        volume_count = 0
        for i, rule in enumerate(self.rules, 1):
            kind = rule["kind"]
            if kind == "box":
                bounds = lambda values: ",".join(f"{v*1000:g}" for v in values)
                target = f"体积盒 [{bounds(rule['low'])}] → [{bounds(rule['high'])}]"
            elif kind == "faces":
                target = "面 " + ",".join(map(str, rule["numbers"]))
            elif kind == "body":
                target = "已有加密体 " + rule["body"]
            else:
                target = "面组 " + ",".join(rule["labels"])
            if kind in ("box", "body"):
                volume_count += 1
                role_hint = f"（体积 {volume_count}）"
            else:
                role_hint = ""
            self.table.insert("end", f"{i}. {target}    {rule['size']*1000:g} mm {role_hint}")
        self.next_boi.set(f"已添加 {volume_count} 个加密体积 / {len(self.rules)} 条规则。")

    def remove(self):
        for index in reversed(self.table.curselection()):
            del self.rules[index]
        self.refresh()

    def commit(self):
        self.app.rules = self.rules
        self.app.rules_label.set(f"{len(self.rules)} 条局部加密规则")
        self.app.view.boxes = [(rule["low"], rule["high"]) for rule in self.rules if rule["kind"] == "box"]
        self.app.view.schedule()
        self.window.destroy()

    def read_faces(self, use_faces):
        if self.cad_faces is not None:
            use_faces()
            return
        self.window.title("正在读取 SpaceClaim 几何面…")
        events = Queue()

        def work():
            try:
                with TemporaryDirectory(prefix="fluent_face_selection_") as folder:
                    path = Path(folder)
                    data = read_refinement_faces(self.app.source, path)
                events.put((data, None))
            except Exception as error:
                events.put((None, error))

        def poll():
            try:
                data, error = events.get_nowait()
            except Empty:
                self.window.after(120, poll)
                return
            self.window.title("局部加密规则")
            self.loading = False
            if error:
                messagebox.showerror("读取几何面", str(error), parent=self.window)
                return
            self.cad_faces = data["faces"]
            self.cad_bodies = data["bodies"]
            use_faces()

        if getattr(self, "loading", False):
            return
        self.loading = True
        Thread(target=work, daemon=True).start()
        self.window.after(120, poll)

    def pick(self):
        self.read_faces(self.pick_ready)

    def pick_body(self):
        if not self.cad_bodies:
            messagebox.showinfo("选择已有加密体", "请在 SpaceClaim 模型根级添加独立包裹体，保存后重新导入。", parent=self.window)
            return
        picker = tk.Toplevel(self.window)
        picker.title("选择 SpaceClaim 中已有的加密体")
        picker.geometry("940x520")
        picker.transient(self.window)
        picker.grab_set()
        panel = ttk.Frame(picker, padding=10)
        panel.pack(side="right", fill="y")
        listing = tk.Listbox(panel, exportselection=False, width=26)
        listing.pack(fill="both", expand=True)
        indices = {face["id"]: index for index, face in enumerate(self.cad_faces)}
        members = [{indices[key] for key in body["faces"] if key in indices} for body in self.cad_bodies]
        for index, body in enumerate(self.cad_bodies, 1):
            listing.insert("end", f"{index}  {body['name']}")

        def highlight(_event=None):
            selected = listing.curselection()
            model.selected = members[selected[0]] if selected else set()
            model.schedule_draw()

        def click(number, _toggle):
            for index, ids in enumerate(members):
                if number in ids:
                    listing.selection_clear(0, "end")
                    listing.selection_set(index)
                    highlight()
                    break

        model = cad.ModelView(picker, self.cad_faces, click)
        model.pack(side="left", fill="both", expand=True)
        listing.bind("<<ListboxSelect>>", highlight)

        def close():
            picker.destroy()
            self.window.grab_set()

        def done():
            selected = listing.curselection()
            if selected:
                self.variables["body"].set(str(selected[0] + 1))
                close()

        ttk.Label(panel, text="请选中包裹体所在的独立实体。").pack(fill="x", pady=6)
        ttk.Button(panel, text="使用所选实体", command=done).pack(fill="x")
        picker.protocol("WM_DELETE_WINDOW", close)

    def pick_projected_box(self):
        def apply(low, high):
            for key, coords in zip(("low", "high"), (low, high)):
                self.variables[key].set(", ".join(f"{value*1000:.12g}" for value in coords))
            count = len(self.rules)
            self.add_ready("box")
            return len(self.rules) > count

        ProjectedBoxDialog(self.window, self.cad_faces, apply)

    def pick_ready(self, box_mode=False):
        picker = tk.Toplevel(self.window)
        picker.title("选面生成体积加密盒" if box_mode else "按几何面编号选择")
        picker.geometry("1000x570" if box_mode else "930x510")
        picker.transient(self.window)
        picker.grab_set()
        chosen = set()
        panel = ttk.LabelFrame(picker,text="选面与加密盒",padding=8)
        panel.pack(fill="y", side="right", padx=(3,8), pady=8)
        selections = ttk.Frame(panel)
        listing = tk.Listbox(selections, selectmode="extended", exportselection=False, width=28, height=6)
        scroll = ttk.Scrollbar(selections, orient="vertical", command=listing.yview)
        listing.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right",fill="y")
        for i, face in enumerate(self.cad_faces, 1):
            listing.insert("end", f"{i}  {face.get('component', '')}")

        offsets = []
        dimensions = tk.StringVar()

        def update_box(*_args):
            if not box_mode:
                return
            model.box = None
            dimensions.set("单击选面；Ctrl＋单击多选。")
            if chosen:
                try:
                    points = np.concatenate([self.cad_faces[i]["points"] for i in sorted(chosen)])
                    low, high = offset_box_from_faces(points, [var.get() for var in offsets])
                    model.box = low, high
                    dimensions.set("盒尺寸（mm） " + " × ".join(f"{v*1000:.3g}" for v in high - low))
                except ValueError as error:
                    dimensions.set(str(error))
            use.configure(state="normal" if model.box is not None else "disabled")
            model.schedule_draw()

        def highlight(_event=None):
            chosen.clear()
            chosen.update(listing.curselection())
            model.selected = chosen
            if not chosen:
                only.set(False)
            isolate.configure(state="normal" if chosen else "disabled")
            model.isolated=bool(chosen and only.get())
            model.schedule_draw()
            update_box()

        def click(number, toggle):
            if not toggle:
                listing.selection_clear(0, "end")
            if toggle and listing.selection_includes(number):
                listing.selection_clear(number)
            else:
                listing.selection_set(number)
            listing.see(number)
            highlight()

        preview=ttk.Frame(picker,padding=(8,8,4,6))
        preview.pack(side="left",fill="both",expand=True)
        toolbar=ttk.Frame(preview)
        toolbar.pack(fill="x",pady=(0,5))
        model=RefinementView(preview,self.cad_faces,click)
        only=tk.BooleanVar(master=picker,value=False)
        def visibility():
            model.isolated=bool(only.get() and chosen)
            model.schedule_draw()
        isolate=ttk.Checkbutton(toolbar,text="只显示选中面",variable=only,command=visibility,state="disabled")
        isolate.pack(side="left")
        ttk.Button(toolbar,text="居中所选面",command=model.fit_selected).pack(side="left",padx=(8,0))
        ttk.Button(toolbar,text="重置视图",command=model.reset).pack(side="left",padx=5)
        if box_mode:
            show_box=tk.BooleanVar(master=picker,value=True)
            def box_visibility():
                model.box_visible=show_box.get()
                model.schedule_draw()
            ttk.Checkbutton(toolbar,text="加密盒",variable=show_box,command=box_visibility).pack(side="right")
        model.pack(fill="both",expand=True)
        ttk.Label(preview,text="左键旋转 · Ctrl＋左键或中键拖动平移 · 滚轮以鼠标为中心缩放\n"
                               "Shift 慢速微调 · Ctrl＋单击多选；隐藏的面仍可在右侧列表选择",
                  justify="left").pack(anchor="w",pady=(5,0))
        selections.pack(fill="both",expand=True)
        listing.pack(side="left",fill="both", expand=True)
        listing.bind("<<ListboxSelect>>", highlight)

        def done():
            if not chosen or (box_mode and model.box is None):
                return
            self.variables["numbers"].set(",".join(str(number+1) for number in sorted(chosen)))
            if box_mode:
                for key, coords in zip(("low", "high"), model.box):
                    self.variables[key].set(", ".join(f"{item*1000:.12g}" for item in coords))
                count = len(self.rules)
                self.add_ready("box")
                if len(self.rules) == count:
                    return
            picker.destroy()
            self.window.grab_set()

        if box_mode:
            grid = ttk.Frame(panel, padding=(0, 8))
            grid.pack(fill="x")
            for col, label in enumerate(("偏移（mm）", "负向", "正向")):
                ttk.Label(grid, text=label).grid(row=0, column=col, padx=4)
            for row, axis in enumerate("XYZ", 1):
                ttk.Label(grid, text=axis).grid(row=row, column=0)
                for col in (1, 2):
                    var = tk.StringVar(value=self.value("padding") or "2")
                    offsets.append(var)
                    ttk.Entry(grid, textvariable=var, width=8).grid(row=row, column=col, padx=4, pady=2)
                    var.trace_add("write", update_box)
            for row,(key,label) in enumerate((("size","参考尺寸（mm）"),("growth","增长率")),4):
                ttk.Label(grid,text=label).grid(row=row,column=0,sticky="w",pady=2)
                ttk.Entry(grid,textvariable=self.variables[key],width=8).grid(row=row,column=1,columnspan=2,sticky="ew")
            ttk.Label(panel, text="正数外扩，0 不变，负数向内收", wraplength=235).pack(fill="x")
            ttk.Label(panel, textvariable=dimensions, wraplength=235).pack(fill="x",pady=(0,5))
        use = ttk.Button(panel, text="添加此加密盒" if box_mode else "使用所选编号",
                         style="VUPrimary.TButton", command=done)
        use.pack(fill="x")
        initial = self.value("numbers").split(",")
        for token in initial:
            if token.strip().isdigit() and 1 <= int(token) <= len(self.cad_faces):
                listing.selection_set(int(token) - 1)
        highlight()
        picker.protocol("WM_DELETE_WINDOW", lambda: (picker.destroy(), self.window.grab_set()))

    def add(self, kind):
        if kind == "faces":
            self.read_faces(lambda: self.add_ready(kind))
        else:
            self.add_ready(kind)

    def value(self, key):
        return self.variables[key].get().strip().replace("，", ",")

    def face_numbers(self):
        try:
            numbers = sorted({int(part.strip()) for part in self.value("numbers").split(",")})
        except ValueError:
            raise ValueError("请选择几何面，或输入以逗号分隔的整数编号，例如 7 或 4,7。") from None
        if numbers[0] < 1 or numbers[-1] > len(self.cad_faces):
            raise ValueError(f"面编号应在 1 至 {len(self.cad_faces)} 之间。")
        return numbers

    def fill_box(self):
        if not self.value("numbers"):
            messagebox.showwarning("生成加密盒角点", "请先选择几何面或填写面编号。", parent=self.window)
            return
        self.read_faces(self.fill_box_ready)

    def fill_box_ready(self):
        try:
            numbers = self.face_numbers()
            points = np.concatenate([self.cad_faces[number - 1]["points"] for number in numbers])
            low, high = offset_box_from_faces(points, [self.value("padding")] * 6)
        except ValueError as error:
            messagebox.showwarning("生成加密盒角点", str(error), parent=self.window)
            return
        for key, coords in (("low", low), ("high", high)):
            self.variables[key].set(", ".join(f"{item * 1000:.12g}" for item in coords))

    def box_corners(self):
        corners = []
        if not self.value("low") or not self.value("high"):
            raise ValueError("请填写加密盒的最小和最大角点，各填三个坐标 X,Y,Z（mm）。"
                             "如果已经选面，可以点「由所选面填入角点」。")
        for key, label in (("low", "最小角点"), ("high", "最大角点")):
            fields = self.value(key).split(",")
            try:
                coords = [float(part.strip()) for part in fields]
            except ValueError:
                coords = []
            if len(coords) != 3 or not all(map(math.isfinite, coords)):
                raise ValueError(f"{label}需要三个有效数字，用逗号分隔，例如 -5, -10, -3。")
            corners.append([value * .001 for value in coords])
        low, high = corners
        if not all(a < b for a, b in zip(low, high)):
            raise ValueError("加密盒的 X、Y、Z 三轴都需要满足最大坐标大于最小坐标。")
        return low, high

    def add_ready(self, kind):
        try:
            try:
                size, growth = float(self.value("size")), float(self.value("growth"))
            except ValueError:
                raise ValueError("请填写目标尺寸和增长率，两个字段都需要数字。") from None
            if not (0 < size < math.inf and 1 <= growth < math.inf):
                raise ValueError("尺寸应大于 0，增长率应至少为 1。")
            rule = dict(kind=kind, size=size * .001, growth=growth)
            if kind == "labels":
                labels = list(dict.fromkeys(name.strip() for name in self.value("labels").split(",") if name.strip()))
                if not labels:
                    raise ValueError("请输入至少一个已命名的面组。")
                rule["labels"] = labels
            elif kind == "faces":
                numbers = self.face_numbers()
                ids = [self.cad_faces[number-1]["id"] for number in numbers]
                if any(set(ids).intersection(other.get("ids", ())) for other in self.rules):
                    raise ValueError("部分面已有独立选面规则，请修改已有规则。")
                rule.update(numbers=numbers, ids=ids)
            elif kind == "box":
                low, high = self.box_corners()
                rule.update(low=low, high=high)
            else:
                body = self.value("body")
                if not body or any(old.get("body") == body for old in self.rules):
                    raise ValueError("请输入尚未添加的 SpaceClaim 根级实体名称或编号。")
                rule["body"] = body
        except ValueError as error:
            messagebox.showwarning("加密参数", str(error), parent=self.window)
            return
        self.rules.append(rule)
        self.refresh()


class MeshingApp:
    def __init__(self, root):
        self.root = root
        self.events = Queue()
        self.session = None
        self.source = None
        self.cache = TemporaryDirectory(prefix="fluent_geometry_")
        self.history = []
        self.rules = []
        self.dirty = False
        self.prepared = None
        self.busy = False
        self.detail = default_details()
        self.stage = 0
        self.quality = None
        self.volume_preview = None
        root.title("Fluent 流体域网格生成")
        root.geometry("1120x740")
        root.minsize(890, 640)
        _vu_theme(root)
        _vu_title(root, "Fluent 网格寻优", "选择已命名的流体域 → 配置局部加密与约束 → 查看候选结果", "脚本 05")
        root.protocol("WM_DELETE_WINDOW", self.close)

        header = ttk.Frame(root, style="VUCard.TFrame", padding=(9, 5))
        header.pack(fill="x", padx=10, pady=(4,3))
        self.open_button = ttk.Button(header, text="选择流体域文件…", command=self.choose_file)
        self.open_button.pack(side="left")
        ttk.Button(header, text="强制退出程序",
                   command=lambda: force_exit(root, getattr(self, "optimization_window", None))).pack(side="right")
        self.reset_button = ttk.Button(header, text="重新导入", command=self.start_import)
        self.reset_button.pack(side="left", padx=8)
        self.back_button = ttk.Button(header, text="返回上一步", command=self.back)
        self.back_button.pack(side="left")
        self.file_label = tk.StringVar()
        self.status = tk.StringVar(value="请选择已命名的 SpaceClaim 流体域。")
        status_card = _vu_status(root, self.status, side="bottom", wrap=800)
        self.cell_total = tk.StringVar(value="最终体单元数  —")
        ttk.Label(status_card, textvariable=self.cell_total, style="VUStep.TLabel").pack(anchor="w")
        file_card = ttk.Frame(root, style="VUCard.TFrame", padding=(9,3))
        file_card.pack(fill="x", padx=10, pady=(0,5))
        path_label = ttk.Label(file_card, textvariable=self.file_label, style="VUSub.TLabel")
        path_label.pack(fill="x")
        file_card.bind("<Configure>", lambda e: path_label.configure(wraplength=max(100,e.width-18)))

        top = ttk.Panedwindow(root, orient="horizontal")
        top.pack(fill="both", expand=True, padx=12)
        scene = ttk.LabelFrame(top, text="01  流体域预览", padding=4)
        scroll_side = ttk.LabelFrame(top, text="02  网格控制", padding=4)
        controls_canvas = tk.Canvas(scroll_side, width=250, bg="#edf4f0", highlightthickness=0)
        scroll = ttk.Scrollbar(scroll_side, orient="vertical", command=controls_canvas.yview)
        controls_canvas.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        controls_canvas.pack(side="left", fill="both", expand=True)
        sidebar = ttk.Frame(controls_canvas, padding=(2,2))
        sidebar_item = controls_canvas.create_window((0,0), window=sidebar, anchor="nw")
        sidebar.bind("<Configure>", lambda e: controls_canvas.configure(scrollregion=controls_canvas.bbox(sidebar_item)))
        controls_canvas.bind("<Configure>", lambda e: controls_canvas.itemconfigure(sidebar_item, width=e.width))
        top.add(scene, weight=4)
        top.add(scroll_side, weight=1)
        self.view = MeshView(scene)
        self.view.pack(fill="both", expand=True)
        self.preview_note = tk.StringVar(value="左键旋转 · Ctrl＋左键或中键平移 · 滚轮缩放")
        ttk.Label(scene, textvariable=self.preview_note).pack(anchor="w", pady=5)

        self.fields = {}
        self.controls = []
        sizing = ttk.LabelFrame(sidebar, text="② 表面网格尺寸（mm）", padding=8)
        sizing.pack(fill="x", pady=(0, 7))
        self.field(sizing, 0, "最小尺寸", "min_size", "0.15")
        self.field(sizing, 1, "最大尺寸", "max_size", "1.50")
        self.field(sizing, 2, "尺寸增长率", "growth", "1.20")
        self.rules_label = tk.StringVar(value="0 条局部加密规则")
        self.rules_button = ttk.Button(sizing, textvariable=self.rules_label,
                                       command=lambda: RefinementDialog(self))
        self.rules_button.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(6, 0))
        self.controls_sidebar = sidebar
        self.manual_cards = (sizing,)
        self.detail_button = ttk.Button(sizing, text="详细网格控制…", command=lambda: edit_details(self))
        self.detail_button.grid(row=4,column=0,columnspan=2,sticky="ew",pady=3)
        self.surface_button = ttk.Button(sizing, text="生成表面网格", command=self.build_surface)
        self.surface_button.grid(row=5, column=0, columnspan=2, sticky="ew", pady=(6, 0))

        domain = ttk.LabelFrame(sidebar, text="③ 边界和流体区域", padding=8)
        domain.pack(fill="x", pady=(0, 7))
        self.regions_button = ttk.Button(domain, text="核对边界并更新区域", command=self.update_regions)
        self.regions_button.pack(fill="x")

        volume = ttk.LabelFrame(sidebar, text="④ 体网格", padding=8)
        volume.pack(fill="x", pady=(0, 7))
        self.field(volume, 0, "壁面棱柱层，0 为关闭", "layers", "5")
        self.field(volume, 1, "棱柱层增长率", "rate", "1.20")
        self.field(volume, 2, "填充类型", "fill", "hexcore",
                   choices=("tetrahedral", "poly-hexcore", "polyhedra", "hexcore"))
        self.volume_button = ttk.Button(volume, text="生成体网格并检查", command=self.build_volume)
        self.volume_button.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(6, 0))
        self.quality_button = ttk.Button(volume, text="网格质量报告…", command=self.show_quality)
        self.quality_button.grid(row=4, column=0, columnspan=2, sticky="ew", pady=(5, 0))
        self.section_button = ttk.Button(volume, text="查看体网格剖面…", command=self.show_section)
        self.section_button.grid(row=5, column=0, columnspan=2, sticky="ew", pady=(5, 0))
        self.save_button = ttk.Button(sidebar, text="⑤ 保存最终网格…", command=self.save)
        self.save_button.pack(fill="x")
        self.compare_button = ttk.Button(sidebar, text="粗 / 中 / 细网格结果对比…",
                                         command=self.compare_results)
        self.compare_button.pack(fill="x", pady=(5, 0))
        self.manual_cards += (domain,volume)

        def scroll_controls(event):
            controls_canvas.yview_scroll(-max(1,abs(event.delta)//120)*3 if event.delta>0 else
                                         max(1,abs(event.delta)//120)*3, "units")
            return "break"
        def bind_controls(widget):
            if not isinstance(widget,(ttk.Entry,ttk.Combobox)):
                widget.bind("<MouseWheel>",scroll_controls,add="+")
            for child in widget.winfo_children():
                bind_controls(child)
        bind_controls(sidebar)
        controls_canvas.bind("<MouseWheel>",scroll_controls)

        logs = ttk.LabelFrame(root, text="03  Fluent 实时日志", padding=(6, 3))
        logs.pack(fill="x", padx=12, pady=9)
        self.log = tk.Text(logs, height=7, wrap="none", state="disabled", font=("Consolas",9), relief="flat")
        scroll = ttk.Scrollbar(logs, command=self.log.yview)
        self.log.configure(yscrollcommand=scroll.set)
        self.log.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        self.set_buttons()
        root.after(100, self.poll)
        root.after(150, self.choose_file)

    def field(self, parent, row, label, name, value, choices=()):
        ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w", pady=2)
        variable = tk.StringVar(value=value)
        self.fields[name] = variable
        if choices:
            widget = ttk.Combobox(parent, textvariable=variable, values=choices, state="readonly", width=13)
        else:
            widget = ttk.Entry(parent, textvariable=variable, width=14)
        widget.grid(row=row, column=1, padx=(8, 0), sticky="ew")
        parent.columnconfigure(1, weight=1)
        self.controls.append((widget, name, "readonly" if choices else "normal"))

    def set_buttons(self):
        for button, enabled in (
            (self.open_button, True), (self.reset_button, self.source is not None),
            (self.back_button, self.stage >= 2),
            (self.rules_button, self.stage == 1), (self.detail_button, self.stage == 1),
            (self.surface_button, self.stage == 1), (self.regions_button, self.stage == 2),
            (self.volume_button, self.stage == 3), (self.save_button, self.stage == 4),
            (self.quality_button, self.quality is not None),
            (self.section_button, self.volume_preview is not None),
        ):
            button.configure(state="normal" if enabled and not self.busy else "disabled")
        for widget, name, enabled_state in self.controls:
            advanced = name in ("layers", "rate", "fill")
            enabled = self.stage <= (3 if advanced else 1)
            widget.configure(state=enabled_state if enabled and not self.busy else "disabled")

    def append_log(self, message):
        self.log.configure(state="normal")
        self.log.insert("end", message)
        count = int(self.log.index("end-1c").split(".")[0])
        if count > 4000:
            self.log.delete("1.0", f"{count-3600}.0")
        self.log.see("end")
        self.log.configure(state="disabled")

    def poll(self):
        lines = []
        for _ in range(320):
            try:
                event, value = self.events.get_nowait()
            except Empty:
                break
            if event == "log":
                lines.append(value)
                continue
            if lines:
                self.append_log("".join(lines))
                lines.clear()
            self.busy = False
            if event == "done":
                stage, note, scene, preview_note, result = value
                cells = result.get("cells")
                self.stage = stage
                self.status.set(note)
                if stage < 4:
                    self.cell_total.set("最终体单元数  —")
                    self.quality = self.volume_preview = None
                elif cells is not None:
                    self.cell_total.set(f"最终体单元数  {cells:,}")
                elif preview_note:
                    self.cell_total.set("最终体单元数  未能读取")
                if "quality" in result:
                    self.quality = result["quality"]
                    filename = result.get("preview")
                    self.volume_preview = self.session.folder / filename if filename else None
                if scene is not None:
                    self.view.set_scene(scene, draw_edges=stage >= 2)
                    self.preview_note.set(preview_note)
                    names = scene[3]
                    names = ["{} ({})".format(*names[zone][::-1]) for zone in sorted(set(scene[2])) if zone in names]
                    if names:
                        self.append_log("边界区域 · " + "，".join(names) + "\n")
                elif preview_note:
                    self.preview_note.set(preview_note)
            else:
                self.dirty = True
                self.status.set("Fluent 任务失败。请查看日志，必要时重新导入。")
                self.append_log(value + "\n")
                messagebox.showerror("Fluent 网格", value.splitlines()[-1], parent=self.root)
            self.set_buttons()
        if lines:
            self.append_log("".join(lines))
        self.root.after(100, self.poll)

    def run_job(self, note, stage, work, show_preview=False):
        self.busy = True
        self.set_buttons()
        self.status.set(note)

        def run():
            try:
                result = work()
                scene = None
                preview_note = ""
                if show_preview:
                    file = result.get("preview")
                    if file:
                        try:
                            scene = load_preview(self.session.folder / file)
                            label = ("几何外表面" if stage == 1 else "网格外表面")
                            preview_note = f"{label} · {len(scene[1]):,} 个边界面 · 左键旋转 · Ctrl＋左键或中键平移 · 滚轮缩放"
                        except (ValueError, OSError, KeyError, StopIteration) as error:
                            detail = str(error) or type(error).__name__
                            self.events.put(("log", "预览不可用 · " + detail + "\n"))
                    if scene is None:
                        preview_note = "本步预览不可用，请查看日志。"
                self.events.put(("done", (stage, result["note"], scene, preview_note, result)))
            except Exception as error:
                self.events.put(("error", str(error)))

        Thread(target=run, daemon=True).start()

    def choose_file(self):
        path = filedialog.askopenfilename(
            parent=self.root, title="选择已命名的 SpaceClaim 流体域",
            initialdir=str(self.source.parent if self.source else Path(__file__).resolve().parent),
            filetypes=[("SpaceClaim 流体域", "*.scdoc")],
        )
        if path:
            source = Path(path)
            if self.source != source:
                self.rules.clear()
                self.rules_label.set("0 条局部加密规则")
                self.view.boxes = []
            self.source = source
            self.start_import()

    def restart(self, source):
        for attempt in range(2):
            try:
                if self.session is not None and (not self.session.alive() or self.session.processes!=self.detail["processes"]):
                    self.session.close(); self.session=None
                if self.session is None:
                    self.session=FluentSession(lambda line:self.events.put(("log",line)),self.detail["processes"])
                    self.session.open(source)
                return self.session.import_geometry(source)
            except Exception as error:
                if self.session is not None:
                    try:self.session.close()
                    finally:self.session=None
                if attempt==0 and (retryable_cad_import(error) or isinstance(error,TimeoutError)):
                    self.events.put(("log","Fluent 会话异常，清理后重新启动一次。\n"))
                    continue
                raise

    def replay(self, stage):
        if stage >= 2 and self.prepared is not None:
            source = self.prepared
        else:
            source = self.source
        display = self.restart(source)
        for action, parameters in self.history[:stage-1]:
            result = self.session.perform(action, **parameters)
            if result.get("preview"):
                display = result
        self.dirty = False
        return display

    def back(self):
        if self.stage < 2:
            return
        previous = self.stage - 1

        def work():
            result = self.replay(previous)
            self.history = self.history[:previous-1]
            return dict(result, note=f"已返回第 {previous} 步。可以调整下一步设置并重新生成。")

        self.run_job(f"正在恢复第 {previous} 步的网格状态…", previous, work, show_preview=True)

    def run_action(self, action, **parameters):
        if self.dirty:
            self.replay(self.stage)
        result = self.session.perform(action, **parameters)
        self.history.append((action, parameters))
        return result

    def start_import(self):
        if not self.source:
            return
        self.file_label.set(self.source.name)
        self.stage = 0
        self.cell_total.set("最终体单元数  —")
        self.quality = self.volume_preview = None
        self.view.clear()
        self.preview_note.set("正在读取流体域")
        source = self.source

        def work():
            result = self.restart(source)
            self.history.clear()
            self.prepared = None
            self.dirty = False
            return dict(result, note="① 几何已读入。可设置并生成表面网格。")

        self.run_job("① 正在启动 Fluent 并导入几何…", 1, work, show_preview=True)

    def build_surface(self):
        try:
            minimum, maximum, growth = (float(self.fields[key].get()) for key in
                                        ("min_size", "max_size", "growth"))
            if not all(map(math.isfinite, (minimum, maximum, growth))):
                raise ValueError
            if not (0 < minimum <= maximum and growth >= 1 and
                    all(minimum*.001 <= rule["size"] <= maximum*.001 for rule in self.rules)):
                raise ValueError
        except ValueError:
            messagebox.showwarning("尺寸参数", "局部目标尺寸应位于全局最小和最大尺寸之间，增长率应至少为 1。",
                                   parent=self.root)
            return

        controls = surface_controls(self.detail)
        def work():
            rules = [dict(rule) for rule in self.rules]
            if any(rule["kind"] != "labels" for rule in rules):
                with TemporaryDirectory(prefix="local_mesh_") as folder:
                    path = Path(folder)
                    prepared = Path(self.cache.name) / "refinement.scdoc"
                    prepared.unlink(missing_ok=True)
                    names = prepare_refinement(self.source, prepared, path, rules)
                for rule, labels in zip(rules, names):
                    rule["labels"] = labels
                self.restart(prepared)
                self.prepared = prepared
                self.dirty = False
            elif self.prepared is not None or self.dirty:
                self.replay(1)
                self.prepared = None
            result = self.run_action("surface", min_size=minimum * .001, max_size=maximum * .001,
                                     growth=growth, rules=rules, surface_controls=controls)
            return dict(result, note="② 表面网格已完成。可以查看局部加密区域。")

        self.run_job("② 正在设置局部加密并生成表面网格…", 2, work, show_preview=True)

    def update_regions(self):
        def work():
            self.run_action("regions")
            return {"note": "③ 边界和流体区域已更新。可设置并生成体网格。"}

        self.run_job("③ 正在识别边界并更新流体区域…", 3, work)

    def build_volume(self):
        try:
            layers = int(self.fields["layers"].get())
            rate = float(self.fields["rate"].get())
            if layers < 0 or not 1 <= rate <= 3:
                raise ValueError
        except ValueError:
            messagebox.showwarning("棱柱层参数", "棱柱层数应为非负整数，增长率应在 1 到 3 之间。",
                                   parent=self.root)
            return
        fill = self.fields["fill"].get()
        settings = volume_settings(self.detail, fill, layers, rate)
        def work():
            result = self.run_action("volume", **settings)
            quality = self.session.perform("quality")
            result.update(quality=quality["quality"], quality_raw=quality["quality_raw"])
            saved = self.session.perform("save_bundle")
            for warning in saved.get("warnings", []): self.events.put(("log", warning+"\n"))
            return dict(result, note="④ 体网格生成并检查完成。可另存为 .msh.h5。")

        self.run_job("④ 正在生成体网格并执行网格检查…", 4, work, show_preview=True)

    def show_section(self, location=None):
        if self.volume_preview is not None:
            SectionDialog(self.root, self.volume_preview, list(self.view.boxes), location)

    def show_quality(self):
        if self.quality is None:
            return
        window = tk.Toplevel(self.root)
        window.title("Fluent 体网格质量报告")
        window.transient(self.root)
        panel = ttk.Frame(window, padding=14)
        panel.pack(fill="both", expand=True)
        report = self.quality
        ttk.Label(panel, text=report["check"]).pack(anchor="w")
        minimum = report.get("volume")
        if minimum is not None:
            ttk.Label(panel, text=f"最小单元体积  {minimum:.6g} m³").pack(anchor="w", pady=(4, 0))
        for key, label, extreme, count_label in (
            ("orth", "正交质量（越大越好）", "minimum", "正交质量 0–0.25"),
            ("skew", "偏斜度（越小越好）", "maximum", "偏斜度 0.90–1"),
        ):
            group = ttk.LabelFrame(panel, text=label, padding=9)
            group.pack(fill="x", pady=(8, 0))
            metric = report["metrics"].get(key)
            if metric is None:
                ttk.Label(group, text="Fluent 未返回该指标，请查看日志。").pack(anchor="w")
                continue
            name = "最小值" if extreme == "minimum" else "最大值"
            text = f"{name}  {metric[extreme]:.6g}      平均值  {metric['average']:.6g}"
            ttk.Label(group, text=text).pack(anchor="w")
            count = metric["poor"]
            if count is not None:
                ratio = count / metric["total"] if metric["total"] else 0
                ttk.Label(group, text=f"{count_label}  {count:,} 个单元（{ratio:.2%}）").pack(anchor="w")
            if metric["worst"] is not None:
                cell, zone, location = metric["worst"]
                coordinates = ", ".join(f"{value*1000:.6g}" for value in location)
                ttk.Label(group, text=f"最差单元 {cell} · {zone} · ({coordinates}) mm").pack(anchor="w")
                if self.volume_preview is not None:
                    path, boxes = self.volume_preview, list(self.view.boxes)
                    ttk.Button(group, text="在剖面定位最差单元",
                               command=lambda point=location: SectionDialog(self.root, path, boxes, point)
                               ).pack(anchor="w", pady=(4, 0))
        ttk.Label(panel, text="低质量区间用于筛查，可结合单元位置和局部网格判断。",
                  padding=(0, 8, 0, 0)).pack(anchor="w")

    def compare_results(self):
        window = tk.Toplevel(self.root)
        window.title("粗、中、细网格的求解结果对比")
        window.transient(self.root)
        panel = ttk.Frame(window, padding=12)
        panel.pack(fill="both", expand=True)
        ttk.Label(panel, text="在相同工况和时间步长下求解后，输入同一项结果，例如压差均值或振幅。",
                  wraplength=470).grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 8))
        for col, label in enumerate(("网格级别", "体单元数", "同一监测量（统一单位）")):
            ttk.Label(panel, text=label).grid(row=1, column=col, padx=4)
        entries = []
        for row, label in enumerate(("粗网格", "中网格", "细网格"), 2):
            ttk.Label(panel, text=label).grid(row=row, column=0, sticky="w", padx=4)
            pair = [ttk.Entry(panel, width=19) for _ in range(2)]
            for col, field in enumerate(pair, 1):
                field.grid(row=row, column=col, padx=4, pady=3)
            entries.append(pair)
        result = tk.StringVar()
        ttk.Label(panel, textvariable=result, wraplength=470).grid(row=6, column=0, columnspan=3, sticky="w")

        def calculate():
            try:
                cells = [int(count.get()) for count, _ in entries]
                values = [float(value.get()) for _, value in entries]
                if not 0 < cells[0] < cells[1] < cells[2] or not all(map(math.isfinite, values)):
                    raise ValueError
            except ValueError:
                result.set("请填写逐级增加的正整数单元数，以及三个有效的监测值。")
                return
            changes = []
            for label, a, b in zip(("粗→中", "中→细"), values, values[1:]):
                relative = f"{abs(a-b)/abs(b):.2%}" if b else "加密后结果为零"
                changes.append(f"{label}        绝对变化 {abs(a-b):.6g}        相对变化 {relative}")
            result.set("\n".join(changes) + "\n相对变化以加密后的结果为基准。")

        ttk.Button(panel, text="计算变化", command=calculate).grid(row=5, column=0, sticky="w", pady=8)

    def save(self):
        path = filedialog.asksaveasfilename(
            parent=self.root, title="选择最终网格文件的保存位置和名称",
            initialdir=str(self.source.parent), initialfile=self.source.stem + "_网格.msh.h5",
            defaultextension=".msh.h5", filetypes=[("Fluent 网格", "*.msh.h5")],
        )
        if not path:
            return
        destination = Path(path)
        if not destination.name.lower().endswith(".msh.h5"):
            messagebox.showwarning("保存格式", "文件名应使用 .msh.h5 扩展名。", parent=self.root)
            return

        def work():
            warnings = export_bundle(self.session.folder, destination.parent, destination.name[:-7])
            for warning in warnings: self.events.put(("log", warning+"\n"))
            return {"note": f"⑤ 已保存 {destination.name}" + ("（工作流保存有警告）" if warnings else "")}

        self.run_job("⑤ 正在保存 Fluent 网格…", 4, work)

    def close(self):
        if self.busy:
            messagebox.showinfo("Fluent 网格", "Fluent 正在执行当前步骤。完成后可以关闭窗口。",
                                parent=self.root)
            return
        if self.session is not None:
            self.session.close()
        self.cache.cleanup()
        self.root.destroy()


# -------------------- Generic Fluent 241 mesh optimization --------------------
LIMITS = dict(Q_mean=.75, S_mean=.30, Q5=.25, S95=.75, N_invalid=0)
SEED = 241
QUALITY_WEIGHTS = {"Q_mean": .2, "S_mean": .2, "Q5": .3, "S95": .3}
DEFAULT_MAX_QUALITY_LOSS = .10
DEFAULT_REFINEMENT_RATIO = 1.35
GRID_SERIES_LEVELS = ("coarse", "medium", "fine", "extra_fine")
HEX_FILLS = ("hexcore", "poly-hexcore")
VOLUME_FILL_CHOICES = ("tetrahedral", "polyhedra", "hexcore", "poly-hexcore")

def parse_histogram(text, total, *, descending=False, minimum=None, maximum=None):
    """Return ascending bins after accounting for Fluent's two endpoint counts."""
    if not text or total <= 0 or '[QUALITY-UNAVAILABLE]' in text:
        return None
    bin_pattern = r'(\d+(?:\s+\d+){99})'
    structured = re.search(r'(?m)^[ \t]*\((\d+)\s+\(' + bin_pattern +
                           r'\)(?:\s+\((\d+)\s+(\d+)\))?\)[ \t]*$', text)
    if structured:
        inside, raw_bins, first_outer, last_outer = structured.groups()
        counts = [int(value) for value in raw_bins.split()]
        first_outer = int(first_outer or 0)
        last_outer = int(last_outer or 0)
        if sum(counts) != int(inside) or int(inside) + first_outer + last_outer != total:
            return None
        if descending:
            counts.reverse()
            first_outer, last_outer = last_outer, first_outer
        # The native limits must corroborate an endpoint overflow before it
        # can be counted in the edge bin. Do not fold in out-of-range values.
        if ((first_outer and (minimum is None or abs(minimum) > 1e-7))
                or (last_outer and (maximum is None or abs(maximum - 1) > 1e-7))):
            return None
        counts[0] += first_outer
        counts[-1] += last_outer
        return counts
    flat = re.search(r'(?m)^[ \t]*\((?:(\d+)\s+)?' + bin_pattern + r'\)[ \t]*$', text)
    if flat:
        count, raw_bins = flat.groups()
        counts = [int(value) for value in raw_bins.split()]
        if sum(counts) == total and (count is None or int(count) == total):
            return counts[::-1] if descending else counts
    gui = re.search(r"Counts:\s*\(" + bin_pattern + r"\)", text)
    if gui:
        counts = list(map(int, gui.group(1).split()))
        if sum(counts) == total: return counts[::-1] if descending else counts
    pairs = re.findall(r'\(\s*(\d+)\s+(\d+)\s*\)', text)
    if len(pairs) != 100:
        return None
    indices, counts = zip(*[(int(a), int(b)) for a, b in pairs])
    if indices in (tuple(range(100)), tuple(range(1, 101))) and sum(counts) == total:
        return list(reversed(counts) if descending else counts)
    return None


def histogram_quantile(counts, p):
    """Conservative bin bounds for the nearest-rank sample quantile."""
    n = sum(counts)
    if n <= 0 or not 0 < p <= 1:
        raise ValueError('empty histogram or invalid quantile')
    rank = max(1, math.ceil(p*n))
    i = int(np.searchsorted(np.cumsum(counts), rank, side='left'))
    return [i/len(counts), (i+1)/len(counts)]


def quality_values(result, limits=LIMITS):
    report = result.get('quality') or {}
    m = report.get('metrics', {})
    q, s = m.get('orth', {}), m.get('skew', {})
    n = result.get('cells')
    # Both independent quality reports must refer to the full volume mesh.
    if n is None and q.get('total') == s.get('total'):
        n = q.get('total')
    qb, sb = q.get('quantile_bounds'), s.get('quantile_bounds')
    state = report.get('check_state', 'unknown')
    row = dict(cells=n, Q_mean=q.get('average'), S_mean=s.get('average'),
               Q5=qb[0] if qb else None, S95=sb[1] if sb else None,
               Q5_upper=qb[1] if qb else None, S95_lower=sb[0] if sb else None,
               N_invalid=0 if state=='clean' else None, check_state=state,
               minimum_volume=report.get('volume'), Q_min=q.get('minimum'), S_max=s.get('maximum'))
    complete = (isinstance(n,int) and n>0 and q.get('total')==n and s.get('total')==n
                and state in ('clean','invalid') and
                all(isinstance(m.get('minimum'),(int,float)) and isinstance(m.get('maximum'),(int,float)) and
                    isinstance(m.get('average'),(int,float)) and 0<=m['minimum']<=m['average']<=m['maximum']<=1
                    for m in (q,s)) and
                all(isinstance(row[k],(float,int)) and math.isfinite(row[k]) and 0<=row[k]<=1
                    for k in ('Q_mean','S_mean','Q5','S95')))
    row['complete'] = bool(complete)
    row['feasible'] = bool(complete and state=='clean' and row['Q_mean']>=limits['Q_mean']
                           and row['S_mean']<=limits['S_mean'] and row['Q5']>=limits['Q5']
                           and row['S95']<=limits['S95'])
    return row


def mesh_quality_score(row):
    """Normalized headroom above the fixed original quality limits."""
    total = 0.0
    for key, weight in QUALITY_WEIGHTS.items():
        higher = key.startswith('Q')
        base = LIMITS[key]
        total += weight * ((row[key]-base)/(1-base) if higher else (base-row[key])/base)
    return max(0., min(1., total))


def pareto_front(rows):
    valid = (r for r in rows if r.get('feasible') and r.get('cells', 0)>0
             and r.get('quality_score') is not None)
    ordered = sorted(valid, key=lambda r: (r['cells'], -r['quality_score'], r['index']))
    front, highest = [], -1.
    for row in ordered:
        if row['quality_score'] > highest:
            front.append(row)
            highest = row['quality_score']
    return front


def choose_compromise(front, max_loss=DEFAULT_MAX_QUALITY_LOSS):
    if not front:
        return None
    floor = (1-max_loss)*max(r['quality_score'] for r in front)
    return max((r for r in front if r['quality_score'] >= floor-1e-12),
               key=lambda r: (r['quality_score']/r['cells'], -r['cells'], -r['index']))


def measure_box_cell_spans(path, cell_count, boxes):
    """Maximum cell bounding-box axis span (mm), assigning cells by box center."""
    raw = path.read_bytes()
    binary = b'face-based grid (binary)' in raw[:1024]
    low = np.full((cell_count+1, 3), np.inf)
    high = np.full((cell_count+1, 3), -np.inf)
    nodes = {}
    for match in (BINARY_SECTION if binary else MESH_SECTION).finditer(raw):
        kind, header = match.groups()[:2]
        _, first, last, _, subtype = (int(t,16) for t in header.split())
        if binary:
            end = raw.find(b')\nEnd of Binary Section', match.end())
            if end < 0: raise ValueError('网格解析缺少二进制段结束标记')
            data = memoryview(raw)[match.end():end]
        else:
            data = match.group(3)
        if kind.endswith(b'10'):
            xyz = (np.frombuffer(data, dtype='<f8' if kind==b'3010' else '<f4') if binary
                   else np.fromstring(data.decode('ascii'), sep=' ')).reshape(-1,3)
            if len(xyz)!=last-first+1: raise ValueError('网格节点数不一致')
            nodes.update(zip(range(first,last+1),xyz))
        else:
            numbers = iter(np.frombuffer(data,dtype='<i4')) if binary else (int(t,16) for t in data.split())
            for _ in range(last-first+1):
                count = subtype if subtype in (2,3,4) else int(next(numbers))
                points = np.array([nodes[int(next(numbers))] for _ in range(count)])
                a,b = int(next(numbers)),int(next(numbers))
                if not (0 <= a <= cell_count and 0 <= b <= cell_count):
                    raise ValueError('单元索引超出已报告的网格单元数')
                lo,hi = points.min(axis=0),points.max(axis=0)
                for cell in (a,b):
                    if cell:
                        np.minimum(low[cell],lo,out=low[cell])
                        np.maximum(high[cell],hi,out=high[cell])
    if not np.isfinite(low[1:]).all() or not np.isfinite(high[1:]).all():
        raise ValueError('不能核实所有体单元的实际尺寸')
    centers = (low[1:]+high[1:])*.5
    spans = (high[1:]-low[1:]).max(axis=1)*1000
    results=[]
    for box in boxes:
        covered = ((centers>=box['low']) & (centers<=box['high'])).all(axis=1)
        results.append(float(spans[covered].max()) if covered.any() else None)
    return results


def next_bo(bounds, rows, rng, limits=LIMITS, nlocal=0, volume_variable=False):
    """Constrained GP BO: log expected improvement + log probability of feasibility.
    Actual invalid/failed evaluations train validity GP, never artificial quality values.
    Candidate pool search (not a claim of exact acquisition maximization).
    """
    from scipy.special import log_ndtr, ndtr
    from sklearn.gaussian_process import GaussianProcessRegressor
    from sklearn.gaussian_process.kernels import ConstantKernel, Matern, WhiteKernel
    import warnings
    from sklearn.exceptions import ConvergenceWarning
    b=np.asarray(bounds); lo,span=b[:,0],b[:,1]-b[:,0]
    x=np.asarray([(np.asarray(r['x'])-lo)/span for r in rows])
    dimensions = len(b)
    pool=rng.random((8192,dimensions))
    feasible=[r for r in rows if r.get('feasible')]
    if feasible:
        incumbent=min(feasible,key=lambda r:r['cells'])
        center=(np.asarray(incumbent['x'])-lo)/span
        local=np.clip(center+rng.normal(0,.12,(2048,dimensions)),0,1)
        pool=np.vstack([pool,local])
    physical=lo+pool*span
    good=np.array([valid_sizes(v,nlocal,volume_variable) for v in physical])
    if len(x):
        # exclude previously evaluated points to numerical tolerance
        good &= np.min(np.max(np.abs(pool[:,None,:]-x[None,:,:]),axis=2),axis=1)>1e-6
    pool=pool[good]; physical=physical[good]
    if not len(pool): raise RuntimeError('BO候选池无合法新参数。')
    def pred(y, idx):
        y=np.asarray(y,float); idx=np.asarray(idx,int)
        if len(y)<2:
            return None
        kernel=ConstantKernel(1.,(.01,100.))*Matern(np.ones(dimensions)*.5,(.03,10.),nu=2.5)+WhiteKernel(1e-5,(1e-8,.1))
        model=GaussianProcessRegressor(kernel=kernel,normalize_y=True,alpha=1e-7,
                                       n_restarts_optimizer=0,random_state=SEED)
        with warnings.catch_warnings():
            warnings.simplefilter('ignore',ConvergenceWarning)
            model.fit(x[idx],y)
        mean,sd=model.predict(pool,return_std=True)
        return mean,np.maximum(sd,1e-8)
    score=np.zeros(len(pool))
    # Model valid topology/mesh-generation separately from continuous quality.
    idx=[i for i,r in enumerate(rows) if r.get('status') not in ('system_error','unknown_quality')]
    y=[float(rows[i].get('check_state')=='clean') for i in idx]
    if len(set(y))>1:
        mu,sd=pred(y,idx)
        score+=log_ndtr((mu-.5)/sd)
    for key,sign in [('Q_mean',1),('S_mean',-1),('Q5',1),('S95',-1)]:
        limit = limits[key]
        idx=[i for i,r in enumerate(rows) if isinstance(r.get(key),(int,float)) and math.isfinite(r[key]) and r.get('complete')]
        result=pred([sign*(rows[i][key]-limit) for i in idx],idx)
        if result is not None:
            mu,sd=result; score+=log_ndtr(mu/sd)
    idx=[i for i,r in enumerate(rows) if isinstance(r.get('cells'),int) and r['cells']>0 and r.get('complete')]
    result=pred([math.log(rows[i]['cells']) for i in idx],idx)
    if feasible and result is not None:
        mu,sd=result; best=math.log(min(r['cells'] for r in feasible))
        z=(best-mu)/sd
        ei=(best-mu)*ndtr(z)+sd*np.exp(-.5*z*z)/math.sqrt(2*math.pi)
        score+=np.log(np.maximum(ei,1e-300))
    else:
        # Feasibility-first; diversify if predicted probabilities are nearly identical.
        if len(x):
            score+=.05*np.min(np.linalg.norm(pool[:,None,:]-x[None,:,:],axis=2),axis=1)
    return physical[int(np.argmax(score))]


class CandidateFailure(RuntimeError):
    def __init__(self,message,stage,kind):
        super().__init__(message); self.stage=stage; self.kind=kind


def classify_failure(exc, stage):
    msg=str(exc).lower()
    if isinstance(exc,(FileNotFoundError,PermissionError,OSError)) and not isinstance(exc,TimeoutError): return 'system_error'
    if any(t in msg for t in ('license','licence','许可证','no space left','disk full','permission denied','not enough space','找不到 fluent')): return 'system_error'
    if isinstance(exc,TimeoutError) or any(t in msg for t in ('fluent 已退出','等待 fluent 超时','broken pipe','connection','rpc')): return 'transient'
    if stage in ('open','import','regions','save'): return 'system_error'
    if stage == 'quality': return 'unknown_quality'
    # Only meshing workflow task failure is attributed to candidate parameters.
    if stage in ('surface','volume') and ('task failed:' in msg or 'mesh generation failed' in msg): return 'mesh_failed'
    return 'system_error'



CAD_IMPORT_ATTEMPTS = 5


def retryable_cad_import(exc):
    message = str(exc).casefold()
    permanent = re.compile(
        r'licen[cs]e|许可证|permissionerror|permission denied|access (is )?denied|拒绝访问|权限不足|'
        r'filenotfounderror|no such file|file not found|(?:file|path|directory) (?:does not exist|not found)|'
        r'cannot find (?:the )?(?:file|path)|找不到[文件路径]|文件不存在|'
        r'disk (?:is )?full|no space left|not enough (?:disk )?space|(?:disk|i/o) error|'
        r'disk quota exceeded|read.only file system|input/output error|磁盘|'
        r'(?:unsupported|invalid) (?:cad |file )?format|(?:file )?format (?:is )?not supported|'
        r'cad reader (?:is )?(?:not installed|not configured|unavailable)|'
        r'\b(?:errno (?:2|5|13|28|30)|winerror (?:2|3|5|39|112))\b'
    )
    if permanent.search(message):
        return False
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return True
    if isinstance(exc, OSError):
        return False
    return any(marker in message for marker in (
        'error in cad import', 'task failed: import geometry', 'spaacis.dll',
        '0xc0000005', 'fluent 已退出', '等待 fluent 超时', 'broken pipe',
        'connection reset', 'connection closed', 'connection aborted', 'rpc unavailable',
    ))


def default_details():
    return dict(processes=4, size_function='Curvature & Proximity', angle=18., cells_gap=1.,
                proximity='edges', transition=.272, buffer=2, peel=1, hex_min=.15,
                volume_max=1.2, volume_growth=1.2, parallel=True)


def surface_controls(d):
    result = dict(SizeFunctions=d['size_function'])
    if 'Curvature' in d['size_function']: result['CurvatureNormalAngle']=d['angle']
    if 'Proximity' in d['size_function']:
        result.update(CellsPerGap=d['cells_gap'], ScopeProximityTo=d['proximity'])
    return result


def volume_settings(d, fill, layers, rate):
    return dict(fill=fill, layers=int(layers), rate=float(rate), transition=d['transition'],
                hex_min_cell_length=d['hex_min']*.001, hex_max_cell_length=d['volume_max']*.001,
                buffer_layers=d['buffer'], peel_layers=d['peel'], volume_growth=d['volume_growth'],
                parallel=d['parallel'])


def export_bundle(src, dest, stem='volume'):
    """Copy real native files only. Keep the prepared CAD with the workflow editing data.
    Do not synthesize a WFT if Fluent did not produce one."""
    warnings=[]
    atomic_copy(src/'volume.msh.h5', dest/(stem+'.msh.h5'))
    wft=src/'volume.wft'; data=src/'volume_workflow_files'
    if not data.is_dir() and (src/'volume.msh_workflow_files').is_dir(): data=src/'volume.msh_workflow_files'
    if wft.is_file(): atomic_copy(wft,dest/(stem+'.wft'))
    else: warnings.append('Fluent 未生成 .wft；网格已保存，请在 Fluent 中补存工作流。')
    if data.is_dir():
        target=dest/(stem+'_workflow_files')
        # Copy complete native editing data; do not delete unrelated files.
        shutil.copytree(data,target,dirs_exist_ok=True)
        if (src/'geometry.scdoc').is_file():
            atomic_copy(src/'geometry.scdoc',target/'geometry.scdoc')
    else: warnings.append('未生成原生 _workflow_files；请检查 Fluent 的任务编辑数据保存首选项。')
    return warnings


def valid_sizes(x, nlocal=0, volume_variable=False):
    if len(x)!=2+nlocal+int(volume_variable) or not np.isfinite(x).all(): return False
    a,b=x[:2]
    return bool(0<a<b and all(a<=v<=b for v in x[2:2+nlocal])
                and (not volume_variable or x[-1]>=a))


def validate_bounds(bounds, nlocal, volume_variable):
    b=np.asarray(bounds,dtype=float)
    if b.shape!=(2+nlocal+int(volume_variable),2) or not np.isfinite(b).all() or np.any(b[:,0]<=0) or np.any(b[:,0]>=b[:,1]):
        raise ValueError('每个尺寸范围必须满足 0 < 下限 < 上限。')
    # Require compatible full rectangle so LHS retains independent marginal strata.
    if b[0,1]>=b[1,0] or any(b[0,1]>a or c>b[1,0] for a,c in b[2:2+nlocal]):
        raise ValueError('为保持LHS各维分层，请确保表面最小尺寸上限≤每个局部下限，局部上限≤表面最大尺寸下限，且表面最小上限<最大下限。')
    if volume_variable and b[-1,0]<b[0,1]: raise ValueError('体网格最大长度下限不得小于表面最小尺寸上限。')
    return b


def lhs_samples(bounds,n,nlocal,volume_variable,seed=SEED):
    from scipy.stats import qmc
    b=validate_bounds(bounds,nlocal,volume_variable)
    if n<2: raise ValueError('LHS至少2组。')
    return qmc.scale(qmc.LatinHypercube(d=len(b),seed=seed).random(n),b[:,0],b[:,1])


def map_rules(rules, ids):
    if sorted(ids)!=list(range(len(rules))): raise ValueError('各局部变量必须一一对应不同的加密规则。')
    result=[]
    for i,j in enumerate(ids):
        r=copy.deepcopy(rules[j]); r['optimization_role']=f'局部加密 {i+1}'; r['original_volume_index']=j+1; result.append(r)
    return result


def describe_rule(r):
    if r['kind']=='box': return '体积盒 '+str([round(v*1000,3) for v in r['low']])+' → '+str([round(v*1000,3) for v in r['high']])
    if r['kind']=='body': return '已有加密体 '+str(r['body'])
    if r['kind']=='labels': return '面组 '+','.join(r['labels'])
    return '面 '+','.join(map(str,r['numbers']))


FEATURE_ROLES = ("进气孔 / 支管", "喉部 / 窄通道", "扩张段 / 近下游", "主管 / 宽流道", "自定义尺度")
ROLE_CELLS = ((16, 10), (20, 14), (20, 11), (20, 12), (16, 10))


def fit_opening_circle(points):
    """Fit a circle only when the points sample its full perimeter."""
    points = np.unique(np.round(points, 7), axis=0)
    if len(points) < 8:
        return None
    offset = points.mean(axis=0)
    centered = points - offset
    xy = np.linalg.lstsq(
        np.column_stack((2 * centered, np.ones(len(points)))),
        np.sum(centered**2, axis=1), rcond=None,
    )[0][:2]
    vectors = centered - xy
    radii = np.linalg.norm(vectors, axis=1)
    radius = radii.mean()
    if radius <= 0 or np.max(np.abs(radii - radius)) > 0.05 * radius:
        return None
    angles = np.sort(np.arctan2(vectors[:, 1], vectors[:, 0]))
    if np.max(np.diff(np.r_[angles, angles[0] + 2 * np.pi])) > np.pi / 2:
        return None
    return offset + xy, float(2 * radius)


def measure_opening(face):
    points = np.asarray(face["points"], dtype=float) * 1000
    facets = np.asarray(face["facets"], dtype=int)
    edges = np.concatenate((facets[:, [0, 1]], facets[:, [1, 2]], facets[:, [2, 0]]))
    edges, counts = np.unique(np.sort(edges, axis=1), axis=0, return_counts=True)
    boundary = points[np.unique(edges[counts == 1])]
    if len(boundary) < 8:
        return None
    center = boundary.mean(axis=0)
    _, singular_values, basis = np.linalg.svd(boundary - center, full_matrices=False)
    if singular_values[1] <= 0 or singular_values[2] > 0.005 * singular_values[1]:
        return None
    fitted = fit_opening_circle((boundary - center) @ basis[:2].T)
    if fitted is None:
        return None
    offset, diameter = fitted
    return center + offset @ basis[:2], basis[2], diameter


def measure_sizing_geometry(data):
    """Measure circular openings and sample transverse sections in CAD coordinates."""
    faces = {face["id"]: face for face in data["faces"]}
    groups = {name: set(ids) & faces.keys() for name, ids in data.get("groups", {}).items()}
    openings = {key: value for key, face in faces.items()
                if (value := measure_opening(face)) is not None}
    info = dict(faces=faces, groups=groups, bodies=data.get("bodies", []),
                openings=openings, features={}, profile=None)
    gas_ids = set().union(*(ids for name, ids in groups.items()
                            if "gas" in name.lower() or "进气" in name))
    gas = [key for key in openings if key in gas_ids]
    pairs = []
    ends = [(key, value) for key, value in openings.items() if key not in gas_ids]
    for i, (first, (center, normal, diameter)) in enumerate(ends):
        for second, (other, other_normal, other_diameter) in ends[i+1:]:
            delta = other - center
            distance = np.linalg.norm(delta)
            if distance <= max(diameter, other_diameter):
                continue
            axis = delta / distance
            if min(abs(axis @ normal), abs(axis @ other_normal)) >= 0.995:
                pairs.append((distance * min(diameter, other_diameter), first, second, axis, distance))
    pairs.sort(key=lambda pair: pair[0], reverse=True)
    if pairs and (len(pairs) == 1 or pairs[1][0] < 0.85 * pairs[0][0]):
        _, first, second, axis, distance = pairs[0]
        origin, _, diameter = openings[first]
        diameter = max(diameter, openings[second][2])
        info["features"]["pipe"] = (diameter, "同轴圆形端面")
        branches = [key for key, (_, normal, width) in openings.items()
                    if key not in (first, second) and abs(normal @ axis) < 0.2
                    and width < diameter]
        if not gas and len(branches) == 1:
            gas = branches
        transverse = np.cross(axis, np.eye(3)[np.argmin(np.abs(axis))])
        transverse /= np.linalg.norm(transverse)
        frame = np.vstack((axis, transverse, np.cross(axis, transverse)))
        surface = np.concatenate([
            np.asarray(face["points"])[face["facets"]] for face in faces.values()
        ]) * 1000
        vertices = (surface.reshape(-1, 3) - origin) @ frame.T
        triangles = np.arange(len(vertices)).reshape(-1, 3)
        samples = []
        for position in np.linspace(0.02, 0.98, 65) * distance:
            section = section_lines(vertices, triangles, 0, position).reshape(-1, 2)
            fitted = fit_opening_circle(section) if len(section) else None
            if fitted is not None and np.linalg.norm(fitted[0]) < 0.05 * fitted[1]:
                samples.append((position, fitted[1]))
        if samples:
            throat = min(value for _, value in samples)
            narrow = [position for position, value in samples if value <= 1.05 * throat]
            if len(narrow) >= 2 and throat < 0.9 * diameter:
                info["features"]["throat"] = (throat, "沿主管轴向截面测量")
                info["profile"] = (origin, axis, min(narrow), max(narrow))
    if len(gas) == 1:
        center, _, diameter = openings[gas[0]]
        info["features"]["gas"] = (diameter, "进气端面" if gas_ids else "唯一小径侧向圆形端面")
        info["gas_center"] = center
    return info


def preview_sizing_geometry(path):
    """Use the imported Fluent surface when the CAD reader is unavailable."""
    points, polygons, zones, names = load_preview(path)
    faces, groups = [], {}
    for zone in np.unique(zones):
        rows = polygons[zones == zone]
        triangles = np.concatenate([rows[:, [0, i, i + 1]] for i in range(1, rows.shape[1] - 1)])
        triangles = triangles[(triangles[:, 0] != triangles[:, 1]) &
                              (triangles[:, 1] != triangles[:, 2]) &
                              (triangles[:, 0] != triangles[:, 2])]
        if not len(triangles):
            continue
        vertices, indices = np.unique(triangles, return_inverse=True)
        key = str(zone)
        faces.append(dict(id=key, points=points[vertices], facets=indices.reshape(-1, 3)))
        name = names.get(zone, ("", key))[1]
        groups[name] = [key]
        groups[name.removeprefix("geometry-")] = [key]
    return measure_sizing_geometry(dict(faces=faces, groups=groups))


def guess_sizing_role(info, rule):
    ids = set(rule.get("ids", []))
    for name in rule.get("labels", []):
        ids.update(info["groups"].get(name, ()))
    if rule["kind"] == "body":
        for index, body in enumerate(info["bodies"], 1):
            if rule["body"] in (body["name"], str(index)):
                ids.update(body["faces"])
    face_points = [info["faces"][key]["points"] for key in ids & info["faces"].keys()]
    if rule["kind"] == "box":
        low, high = np.asarray([rule["low"], rule["high"]]) * 1000
    elif face_points:
        points = np.concatenate(face_points) * 1000
        low, high = points.min(axis=0), points.max(axis=0)
    else:
        return None, None
    matching_openings = ids & info["openings"].keys()
    if len(ids) == len(matching_openings) == 1:
        center, _, diameter = info["openings"][next(iter(matching_openings))]
        if "gas_center" in info and np.linalg.norm(center - info["gas_center"]) < 1e-6:
            return 0, None
        return 4, diameter
    profile = info["profile"]
    if profile is None:
        return None, None
    origin, axis, start, end = profile
    midpoint = (low + high) / 2
    location = (midpoint - origin) @ axis
    throat = info["features"]["throat"][0]
    gas_center = info.get("gas_center")
    if gas_center is not None:
        gas_location = (gas_center - origin) @ axis
        gas_arm = gas_center - origin - gas_location * axis
        if np.linalg.norm(gas_arm) > 0 and abs(location - gas_location) <= throat:
            relative = (midpoint - origin) @ (gas_arm / np.linalg.norm(gas_arm))
            if relative > throat / 2:
                return 0, None
    span = (high - low) @ np.abs(axis)
    if start - throat/2 <= location <= end + throat/2 and span <= end - start + 2*throat:
        return 1, None
    pipe = info["features"]["pipe"][0]
    if start - 3*pipe <= location <= end + 3*pipe:
        return 2, None
    return 3, None


def recommended_size_bounds(features, local_specs, volume_variable,
                            surface_max=(1.0, 2.0), core_max=(0.8, 1.6)):
    local_ranges = []
    for role, manual_length, existing in local_specs:
        key = ("gas", "throat", "throat", "pipe", None)[role] if role is not None else None
        length = manual_length or features.get(key)
        if length is None:
            local_ranges.append(existing)
        else:
            fine, coarse = ROLE_CELLS[role]
            local_ranges.append((length / fine, length / coarse))
    narrow = min(features.values())
    wide = features.get("pipe")
    if wide is not None:
        surface_max = (wide / 20, wide / 12.5)
        core_max = (wide / 20, wide / 11.5)
    hi_floor = max([surface_max[0], *(value[1] for value in local_ranges)])
    lo_cap = min([narrow * 0.05, hi_floor * 0.5, *(value[0] for value in local_ranges)])
    bounds = [(0.6 * lo_cap, lo_cap),
              (hi_floor, max(surface_max[1], 1.25 * hi_floor)), *local_ranges]
    if volume_variable:
        core_floor = max(core_max[0], lo_cap)
        bounds.append((core_floor, max(core_max[1], 1.25 * core_floor)))
    return validate_bounds(bounds, len(local_specs), volume_variable)


# Common settings editor, using the same worker functions in manual and optimization modes.
def setting_field(parent, row, label, value, choices=()):
    ttk.Label(parent,text=label).grid(row=row,column=0,sticky='w',padx=6,pady=5)
    var=tk.StringVar(value=str(value))
    w=ttk.Combobox(parent,textvariable=var,values=choices,state='readonly',width=27) if choices else ttk.Entry(parent,textvariable=var,width=28)
    w.grid(row=row,column=1,sticky='ew',padx=6,pady=5); parent.columnconfigure(1,weight=1)
    return var


def read_details(v):
    d={k:var.get() for k,var in v.items()}
    for k in ('processes','buffer','peel'): d[k]=int(d[k])
    for k in ('angle','cells_gap','transition','hex_min','volume_max','volume_growth'): d[k]=float(d[k])
    d['parallel']=d['parallel']=='Yes'
    if not (1<=d['processes']<=256 and d['buffer']>=0 and d['peel']>=0 and 0<d['angle']<=180 and
            d['cells_gap']>0 and d['transition']>0 and 0<d['hex_min']<=d['volume_max'] and d['volume_growth']>=1 and
            all(math.isfinite(d[k]) for k in ('angle','cells_gap','transition','hex_min','volume_max','volume_growth'))):
        raise ValueError('详细网格控制参数超出有效范围。')
    return d


def add_detail_fields(frames, d):
    imp,surf,bl,vol=frames
    spec=[(imp,'processes','Meshing Processes',()),
          (surf,'size_function','Size Functions',('Curvature & Proximity','Curvature','Proximity')),
          (surf,'angle','Curvature Normal Angle [deg]',()),(surf,'cells_gap','Cells Per Gap',()),
          (surf,'proximity','Scope Proximity To',('edges','faces','faces-and-edges')),
          (bl,'transition','Transition Ratio',()),
          (vol,'buffer','Buffer Layers',()),(vol,'peel','Peel Layers',()),
          (vol,'hex_min','Min Cell Length [mm]（手动模式）',()),
          (vol,'volume_max','Max Cell Length [mm]（手动/非Hexcore）',()),
          (vol,'volume_growth','Growth Rate（非Hexcore）',()),(vol,'parallel','Parallel Meshing',('Yes','No'))]
    rows={}; vars={}
    for frame,key,label,choices in spec:
        row=rows.get(frame,0); rows[frame]=row+1
        vars[key]=setting_field(frame,row,label,('Yes' if d[key] else 'No') if key=='parallel' else d[key],choices)
    return vars


def edit_details(app):
    win=tk.Toplevel(app.root); win.title('详细网格控制（Fluent 工作流）'); win.transient(app.root); win.grab_set()
    nb=ttk.Notebook(win); nb.pack(fill='both',expand=True,padx=10,pady=10)
    frames=[]
    for name in ('Import Geometry','Surface Mesh','Boundary Layers','Volume Mesh'):
        f=ttk.Frame(nb,padding=12); nb.add(f,text=name); frames.append(f)
    vals=add_detail_fields(frames,app.detail)
    def apply():
        try: new=read_details(vals)
        except Exception as e: messagebox.showerror('输入检查',str(e),parent=win); return
        if new['processes']!=app.detail['processes']: app.dirty=True
        app.detail=new; win.destroy()
    ttk.Button(win,text='应用',command=apply).pack(fill='x',padx=10,pady=8)


class CompactEngine:
    """Preserve native bundles for the observed non-dominated candidates."""
    def __init__(self, source, rules, bounds, settings, folder, notify, stop, pause, lhs, bo, limits):
        self.source=source; self.rules=rules; self.bounds=bounds; self.settings=settings; self.folder=folder
        self.notify=notify; self.stop=stop; self.pause=pause; self.lhs=lhs; self.bo=bo; self.limits=limits
        self.nlocal=len(rules); self.volume_variable=settings['fill'] in HEX_FILLS
        self.rows=[]; self.best=None; self.best_quality=None; self.calls=0; self.rng=np.random.default_rng(SEED+1)
        self.warnings=[]; self.design=None
        self.front_store={}; self.front=[]
        self.max_loss=settings.get("max_quality_loss", DEFAULT_MAX_QUALITY_LOSS)
        self.reuse_session=False
        self.session=None
    def log(self,msg): self.notify('log',str(msg).rstrip())
    def checkpoint(self):
        while self.pause.is_set() and not self.stop.is_set():
            self.notify('status','已暂停，等待继续或结束。'); self.stop.wait(.25)
        return not self.stop.is_set()
    def progress(self,n,label):
        self.notify('round',(n,label)); self.notify('status',label)
    def preview(self,session,result,label,section=False):
        filename=result.get('preview')
        if not filename: self.notify('preview',(None,label,None)); return
        try:
            # Keep only the current volume preview in the run temp directory.
            path=session.folder/filename
            scene=load_preview(path)
            if section:
                self.preview_id=getattr(self,'preview_id',0)+1
                # A unique temp file prevents a section window reading partially overwritten data.
                target=self.temp/f'preview_{self.preview_id}.msh'; atomic_copy(path,target)
            else: target=None
            self.notify('preview',(scene,label+("（大网格表面抽样预览）" if len(scene[1])>=100000 else ""),target))
        except Exception as exc: self.log('预览不可用：'+str(exc)); self.notify('preview',(None,label,None))
    def preserve_candidate(self, session, quality, row, front):
        archive = self.folder/'pareto_meshes'
        archive.mkdir(exist_ok=True)
        key = row['index']
        target = archive/f'candidate_{key:04d}'
        saved = session.perform('save_bundle')
        with TemporaryDirectory(prefix='candidate_', dir=archive) as d:
            stage=Path(d)/'bundle'; stage.mkdir()
            warnings = export_bundle(session.folder, stage, 'volume')
            stage.rename(target)
        warnings=list(dict.fromkeys(saved.get('warnings',[])+warnings))
        self.front_store[key]=(target,copy.deepcopy(quality),warnings)
        keep={r['index'] for r in front}
        for prior in tuple(self.front_store):
            if prior not in keep:
                folder,_,_=self.front_store.pop(prior)
                try: shutil.rmtree(folder)
                except OSError as exc: self.log('清理已被支配候选的文件失败：'+str(exc))
        self.front=front
        self.best=choose_compromise(front,self.max_loss)
        self.best_quality=self.front_store[self.best['index']][1]
        for warning in warnings: self.log(warning)

    def export_recommendation(self):
        if self.best:
            src,_,warnings = self.front_store[self.best['index']]
            self.warnings=list(dict.fromkeys(warnings+export_bundle(src,self.folder,'volume')))

    def generate_grid_series(self,prepared,resolved):
        """Use the archived, least-cell feasible mesh; refinement is outside BO."""
        if not self.front:
            return '没有合格粗网格，未生成网格序列。'
        coarse=self.front[0]  # Pareto sorted by cells, ties prefer higher quality.
        ratio=self.settings.get('refinement_ratio',DEFAULT_REFINEMENT_RATIO)
        if not math.isfinite(ratio) or not 1 < ratio <= 2:
            raise ValueError('名义线性细化比须大于 1 且不超过 2。')
        folder=self.folder/'grid_independence'
        folder.mkdir()
        src,_,_=self.front_store[coarse['index']]
        atomic_copy(src/'volume.msh.h5',folder/'coarse.msh.h5')
        records=[dict(coarse,level='coarse',scale=1.,file='coarse.msh.h5',
                      series_attempt=1,target_scale=1.,size_adjustment=1.)]
        attempts=list(records)
        names=['h_min','h_max']+[f'local_{i+1}' for i in range(self.nlocal)]+['volume_max']
        def report():
            fields=['level','source_candidate','file','status','feasible','cells','nominal_ratio','scale',
                    'effective_ratio_from_previous','ratio_above_1_3','Q_mean','S_mean','Q5','S95',
                    'Q_min','S_max','N_invalid','resolution_check','box_spans_mm','error',*names,
                    'series_attempt','target_scale','size_adjustment','check_state','minimum_volume']
            def write(filename, rows):
                with (folder/filename).open('w',encoding='utf-8-sig',newline='') as stream:
                    out=csv.DictWriter(stream,fieldnames=fields); out.writeheader()
                    for row in rows:
                        a,b=row.get('previous_cells'),row.get('cells')
                        r=(b/a)**(1/3) if a and b else None
                        sizes=list(row['x'])
                        if not self.volume_variable:
                            sizes.append(self.settings['volume']['hex_max_cell_length']*1000*row['scale'])
                        out.writerow({**{k:row.get(k) for k in fields},**dict(zip(names,sizes)),
                                      'source_candidate':coarse['index'],'nominal_ratio':ratio,
                                      'effective_ratio_from_previous':r,
                                      'ratio_above_1_3':r>1.3 if r is not None else None})
            write('grid_series.csv',records)
            write('grid_attempts.csv',attempts)
        report()
        trial_index=len(self.rows)
        for level in GRID_SERIES_LEVELS[1:]:
            prev=records[-1]  # Previous level must have been accepted.
            target_scale=prev['scale']/ratio
            adjustments=[1.,.98,1.02,.96,1.04,.94,1.06]
            filename=level+'.msh.h5'
            for attempt in range(1,8):
                if not self.checkpoint():
                    return '已停止细化，保留已保存的网格。'
                adjustment=adjustments.pop(0)
                scale=target_scale*adjustment
                x=[v*scale for v in coarse['x']]
                trial_index+=1
                self.notify('status',f'网格序列：生成 {level}（第 {attempt}/7 次，尺寸倍率 {scale:.6g}）')
                row,_=self.evaluate(prepared,resolved,x,'细化 '+level,trial_index,
                                    series_target=folder/filename,scale=scale,
                                    series_previous_cells=prev['cells'])
                entry=dict(row,level=level,scale=scale,file=filename if row['feasible'] else '',
                           previous_cells=prev['cells'],series_attempt=attempt,
                           target_scale=target_scale,size_adjustment=adjustment)
                attempts.append(entry)
                if attempt==1:
                    records.append(entry)
                else:
                    records[-1]=entry
                report()
                if row['feasible']:
                    self.log(f'{level} 第 {attempt}/7 次通过，保存并进入下一档。')
                    break
                self.log(f'{level} 第 {attempt}/7 次未通过：{row["status"]}。')
                if row['status'] in ('cad_import_error','system_error'):
                    return f'{level} 遇到 {row["status"]}，停止细化并保留已保存的网格。详见 grid_attempts.csv 和日志。'
                # A low actual ratio calls for a smaller mesh size first;
                # preserve the original order of the remaining candidates otherwise.
                a,b=prev['cells'],row.get('cells')
                if b and (b/a)**(1/3)<=1.3:
                    adjustments.sort(key=lambda v: v>=1.)
            else:
                saved=sum(bool(r['file']) for r in records)
                return f'{level} 7 次尝试仍不合格，已保存 {saved}/{len(GRID_SERIES_LEVELS)} 档，停止而不跳档。详见 grid_attempts.csv。'
        counts=[r['cells'] for r in records]
        ratios=[(b/a)**(1/3) for a,b in zip(counts,counts[1:])]
        if any(r<=1.3 for r in ratios):
            return '网格序列实际细化比检查异常，请检查 grid_series.csv。'
        counts_text=' / '.join(f'{n:,}' for n in counts)
        return f'{len(records)} 档已保存（{counts_text} 单元）；尚需求解验证。'

    def evaluate(self,prepared,resolved,x,phase,index,*,series_target=None,scale=1.,series_previous_cells=None):
        row=dict(index=index,phase=phase,x=list(map(float,x)),feasible=False,complete=False,attempts=0)
        start=time.monotonic()
        import_attempt = 0
        import_errors = []
        other_retry_used = False
        while True:
            row['attempts'] += 1
            self.calls += 1
            stage = 'open'
            retry_import = False
            cleanup_error = None
            session = None
            keep_session = False
            try:
                self.log(f"候选 {index} / {phase} / 参数 {list(x)}")
                if self.reuse_session and self.session is not None:
                    if not self.session.alive() or self.session.processes!=self.settings['processes']:
                        self.session.close(); self.session=None
                    else:
                        session=self.session
                if session is None:
                    session=FluentSession(self.log,self.settings['processes'])
                    if self.reuse_session:self.session=session
                    self.progress(0,f'{phase} {index}：启动 Fluent / 导入几何（第 {import_attempt + 1}/{CAD_IMPORT_ATTEMPTS} 次）')
                    session.open(prepared)
                else:
                    self.progress(0,f'{phase} {index}：复用 Fluent / 重置网格及导入几何')
                stage = 'import'
                import_attempt += 1
                session.import_geometry(prepared)
                if import_errors:
                    row['error'] = '\n\n'.join(import_errors)
                    self.log(f'{phase} {index}：第 {import_attempt}/{CAD_IMPORT_ATTEMPTS} 次 CAD 导入成功。')
                self.progress(1,f'{phase} {index}：局部尺寸 / 表面网格')
                rules=copy.deepcopy(resolved)
                for rule,v in zip(rules,x[2:2+self.nlocal]): rule['size']=float(v)*.001
                rules.sort(key=lambda r:r['size'],reverse=True)
                stage='surface'; surf=session.perform('surface',min_size=float(x[0])*.001,max_size=float(x[1])*.001,
                    growth=self.settings['surface_growth'],rules=rules,surface_controls=self.settings['surface_controls'])
                self.preview(session,surf,f'候选 {index} / 表面网格')
                self.progress(2,f'{phase} {index}：描述几何 / 更新边界与区域')
                stage='regions'; session.perform('regions')
                self.progress(3,f'{phase} {index}：添加边界层')
                stage='layers'; v=copy.deepcopy(self.settings['volume'])
                session.perform('layers',**v)
                self.progress(4,f'{phase} {index}：生成体网格')
                stage='volume'
                if self.volume_variable:
                    v['hex_min_cell_length']=float(x[0])*.001; v['hex_max_cell_length']=float(x[-1])*.001
                elif series_target is not None:
                    v['hex_max_cell_length']*=scale
                result=session.perform('volume',layers_done=True,**v)
                self.preview(session,result,f'候选 {index} / 体网格',True)
                self.progress(5,f'{phase} {index}：网格检查与质量分布')
                stage='quality'; q=session.perform('quality'); q['cells']=result.get('cells') or q.get('cells')
                values=quality_values(q,self.limits)
                if not values['complete']:
                    self.log('质量统计不完整，原会话重试一次。')
                    repeat=session.perform('quality'); repeat['cells']=q.get('cells') or repeat.get('cells')
                    if quality_values(repeat,self.limits)['complete']: q=repeat; values=quality_values(q,self.limits)
                row.update(values); row['status']='feasible' if row['feasible'] else ('infeasible' if row['complete'] else 'unknown_quality')
                if row['status']=='unknown_quality': self.log('该样本统计仍不完整，不进入质量代理模型。')
                boxes=[r for r in rules if r.get('max_span_mm') is not None]
                if row['feasible'] and boxes:
                    try:
                        actual=measure_box_cell_spans(session.folder/result['preview'],row['cells'],boxes)
                        row['resolution_check']='pass' if all(
                            v is not None and v <= rule['max_span_mm']*(1+1e-8)
                            for v,rule in zip(actual,boxes)) else 'fail'
                        row['box_spans_mm']=json.dumps({str(r['original_volume_index']):v for r,v in zip(boxes,actual)})
                    except Exception as exc:
                        self.log('关键区实际分辨率无法核实：'+str(exc))
                        row['resolution_check']='unverified'
                    if row['resolution_check']!='pass':
                        row.update(feasible=False,status='resolution_'+row['resolution_check'])
                if row['feasible'] and series_previous_cells is not None:
                    actual_ratio=(row['cells']/series_previous_cells)**(1/3)
                    if actual_ratio<=1.3:
                        row.update(feasible=False,status='ratio_infeasible',
                                   error=f'实际细化比 {actual_ratio:.8g} 不大于 1.3')
                if row['feasible']:
                    row['quality_score']=mesh_quality_score(row)
                row['seconds']=time.monotonic()-start
                improved=False
                if series_target is not None:
                    if row['feasible']:
                        stage='save'; self.progress(6,f'{phase}：保存网格')
                        session.perform('save_mesh')
                        atomic_copy(session.folder/'volume.msh.h5',series_target)
                else:
                    front=pareto_front([*self.rows,row])
                    improved=any(r['index']==index for r in front)
                    if improved:
                        stage='save'; self.progress(6,f'{phase} {index}：保存帕累托候选及工作流')
                        self.preserve_candidate(session,q['quality'],row,front)
                self.progress(7,f'候选 {index} 完成：{row["status"]}')
                keep_session=self.reuse_session and session.alive()
                return row,improved
            except Exception as exc:
                self.log(f"候选 {index} / {stage} 异常堆栈\n{traceback.format_exc()}")
                if stage == 'import':
                    message = f'{phase} {index} / CAD 导入第 {import_attempt}/{CAD_IMPORT_ATTEMPTS} 次失败：{exc}'
                    import_errors.append(message)
                    self.log(message)
                    retry_import = (
                        import_attempt < CAD_IMPORT_ATTEMPTS
                        and not self.stop.is_set()
                        and retryable_cad_import(exc)
                    )
                else:
                    kind = classify_failure(exc, stage)
                    self.log(f'候选 {index} / {stage} / {kind}: {exc}')
                    if (kind == 'transient' and not other_retry_used
                            and import_attempt < CAD_IMPORT_ATTEMPTS and not self.stop.is_set()):
                        other_retry_used = True
                        continue
                    status = 'system_error' if kind in ('system_error','transient') else kind
                    keep_session=self.reuse_session and session is not None and session.alive() and status in ('mesh_failed','unknown_quality')
                    row.update(feasible=False,complete=False,quality_score=None,status=status,
                               error='\n\n'.join([*import_errors, str(exc)]),check_state='unknown',
                               seconds=time.monotonic()-start)
                    return row,False
            finally:
                try:
                    if session is not None and not keep_session:
                        if self.session is session:self.session=None
                        session.close()
                except Exception as exc:
                    cleanup_error = 'Fluent 关闭或临时目录清理失败：' + str(exc)
                    self.log(cleanup_error)
            if cleanup_error is not None:
                import_errors.append(cleanup_error)
            if retry_import and cleanup_error is None:
                self.log(f'{phase} {index}：已清理本次会话，将用新会话和原参数重新导入。')
                continue
            row.update(feasible=False,complete=False,quality_score=None,status='cad_import_error',
                       error='\n\n'.join(import_errors),check_state='unknown',
                       seconds=time.monotonic()-start)
            return row,False
    def run(self):
        start=time.monotonic(); reason='达到计算预算'; temp=TemporaryDirectory(prefix='FluentOpt_'); self.temp=Path(temp.name)
        series='未完成优化，未启动自动细化。'
        # The temp directory lives until GUI closes, so the final current preview remains available.
        self.temp_owner=temp
        try:
            self.design=lhs_samples(self.bounds,self.lhs,self.nlocal,self.volume_variable)
            self.notify('design',self.design.tolist())
            if not self.checkpoint(): reason='人工结束'; return
            if self.rules:
                prepared=self.temp/'prepared.scdoc'; self.notify('status','正在创建固定局部加密几何…')
                names=prepare_refinement(self.source,prepared,self.temp,self.rules)
                resolved=[dict(r,labels=l) for r,l in zip(self.rules,names)]
                if len(resolved)!=self.nlocal or any(not r['labels'] for r in resolved): raise RuntimeError('局部加密标签解析不完整。')
            else: prepared=self.source; resolved=[]
            unknown=0
            for phase,budget in [('LHS',self.lhs),('BO',self.bo)]:
                for i in range(budget):
                    if not self.checkpoint(): reason='人工结束'; return
                    if phase=='LHS': x=self.design[i]
                    else:
                        self.progress(0,f'BO {i+1}/{budget}：拟合代理模型')
                        x=next_bo(self.bounds,self.rows,self.rng,self.limits,self.nlocal,self.volume_variable)
                    if not self.checkpoint(): reason='人工结束'; return
                    row,improved=self.evaluate(prepared,resolved,x,phase,len(self.rows)+1)
                    self.rows.append(row); self.notify('sample',(dict(row),dict(self.best) if self.best else None))
                    if row['status'] == 'cad_import_error':
                        reason = f'CAD 导入中止：{phase} {row["index"]}（详见 candidates.csv 和日志）'
                        return
                    if row['status']=='system_error': reason='系统异常：'+row.get('error',''); return
                    if self.stop.is_set(): reason='人工结束'; return
                    unknown=unknown+1 if row['status']=='unknown_quality' else 0
                    if unknown>=3: reason='连续3组质量统计不完整，停止以防错误优化'; return
            if self.checkpoint():
                try:
                    series=self.generate_grid_series(prepared,resolved)
                except Exception as exc:
                    series='网格序列生成异常：'+str(exc)
                    self.log(traceback.format_exc())
        except Exception as exc:
            reason='异常终止：'+str(exc); self.log(traceback.format_exc())
        finally:
            try: self.export_recommendation()
            except Exception as exc:
                self.log(traceback.format_exc())
                reason='推荐网格导出失败：'+str(exc)
                self.warnings.append(str(exc))
                self.best=None
            self.notify('finished',dict(reason=reason,best=self.best,seconds=time.monotonic()-start,calls=self.calls,warnings=self.warnings,series=series))


class OptimizationWindow:
    def __init__(self,app,folder,bounds,rules,settings,lhs,bo,limits):
        from matplotlib.figure import Figure
        from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
        self.app=app; self.folder=folder; self.bounds=bounds; self.rules=rules; self.settings=settings
        self.lhs=lhs; self.bo=bo; self.limits=limits; self.rows=[]; self.best=None; self.finished=False
        self.names=['h_min','h_max']+[f'local_{i+1}' for i in range(len(rules))]+(['hex_max'] if settings['fill'] in HEX_FILLS else [])
        self.events=Queue(); self.stop=Event(); self.pause=Event(); self.design=None; self.preview_path=None
        self.window=tk.Toplevel(app.root); self.window.title('初始网格自动寻优 · LHS + GP-BO'); self.window.geometry('1450x950'); self.window.minsize(1000,720)
        self.window.protocol('WM_DELETE_WINDOW',self.close)
        _vu_title(self.window, '网格寻优监控', '逐轮检查几何、网格质量与候选结果', 'LHS / BO')
        head=ttk.Frame(self.window,style='VUCard.TFrame',padding=8); head.pack(fill='x',padx=10,pady=(0,5))
        self.summary=tk.StringVar(value=f'LHS 0/{lhs} · BO 0/{bo} · 最优网格 —')
        self.status=tk.StringVar(value='准备优化'); self.round_status=tk.StringVar(value='当前轮：等待')
        ttk.Label(head,textvariable=self.summary).pack(anchor='w'); self.progress=ttk.Progressbar(head,maximum=lhs+bo); self.progress.pack(fill='x',pady=(2,5))
        ttk.Label(head,textvariable=self.round_status).pack(anchor='w'); self.round_progress=ttk.Progressbar(head,maximum=7); self.round_progress.pack(fill='x',pady=(2,5))
        status_label = ttk.Label(head, textvariable=self.status, wraplength=1300)
        status_label.pack(anchor='w')
        head.bind('<Configure>', lambda event: status_label.configure(wraplength=max(1, event.width-16)))
        ttk.Label(head,text=f"{settings['fill']} | 棱柱层 {settings['volume']['layers']} | 局部规则 {len(rules)} | Qmean≥{limits['Q_mean']:.4f} Smean≤{limits['S_mean']:.4f} Q5≥{limits['Q5']:.4f} S95≤{limits['S95']:.4f}").pack(anchor='w')
        ctl=ttk.Frame(head); ctl.pack(fill='x',pady=5)
        ttk.Button(ctl, text="强制退出程序", command=lambda: force_exit(self.window, self)).pack(side="right")
        self.pause_btn=ttk.Button(ctl,text='暂停（本轮完成后）',command=self.do_pause); self.pause_btn.pack(side='left')
        self.resume_btn=ttk.Button(ctl,text='继续',command=self.do_resume,state='disabled'); self.resume_btn.pack(side='left',padx=5)
        self.stop_btn=ttk.Button(ctl,text='结束并生成报告',command=self.do_stop); self.stop_btn.pack(side='left',padx=5)
        ttk.Button(ctl,text='打开结果目录',command=self.open_folder).pack(side='left',padx=5)
        self.section_btn=ttk.Button(ctl,text='当前体网格剖面',command=self.section,state='disabled'); self.section_btn.pack(side='left',padx=5)
        viewport = ttk.Frame(self.window)
        self.scroll_canvas = tk.Canvas(viewport, highlightthickness=0, yscrollincrement=20)
        self.page_scrollbar = ttk.Scrollbar(viewport, orient='vertical', command=self.scroll_canvas.yview)
        self.page_scrollbar.pack(side='right', fill='y')
        self.scroll_canvas.configure(yscrollcommand=self.page_scrollbar.set)
        self.scroll_canvas.pack(side='left', fill='both', expand=True)
        self.page = ttk.Frame(self.scroll_canvas)
        page_item = self.scroll_canvas.create_window(0, 0, window=self.page, anchor='nw')
        def fit_page(event):
            if event.width > 1:
                self.scroll_canvas.itemconfigure(page_item, width=event.width)
        self.scroll_canvas.bind('<Configure>', fit_page)
        self.page.bind('<Configure>',
                       lambda event: self.scroll_canvas.configure(scrollregion=self.scroll_canvas.bbox(page_item)))
        main = ttk.Panedwindow(self.page, orient='horizontal')
        lower = ttk.Panedwindow(self.page, orient='horizontal')
        left=ttk.LabelFrame(main,text='当前网格预览',padding=4); right=ttk.LabelFrame(main,text='优化曲线',padding=4); main.add(left,weight=1); main.add(right,weight=1)
        self.mesh=MeshView(left); self.mesh.boxes=[(r['low'],r['high']) for r in rules if r['kind']=='box']; self.mesh.pack(fill='both',expand=True)
        self.mesh.unbind('<MouseWheel>')
        self.mesh.bind('<Control-MouseWheel>', self.mesh.wheel)
        ttk.Label(left,text='左键旋转 · Ctrl＋左键平移 · Ctrl＋滚轮缩放').pack(anchor='w')
        self.meshnote=tk.StringVar(value='等待网格'); self.metrics=tk.StringVar(value='等待质量统计')
        mesh_note = ttk.Label(left, textvariable=self.meshnote, wraplength=460)
        metrics = ttk.Label(left, textvariable=self.metrics, wraplength=460)
        mesh_note.pack(anchor='w')
        metrics.pack(anchor='w')
        def wrap_mesh_labels(event):
            width = max(1, event.width-8)
            mesh_note.configure(wraplength=width)
            metrics.configure(wraplength=width)
        left.bind('<Configure>', wrap_mesh_labels)
        self.fig=Figure(figsize=(7,5),dpi=90,layout='constrained'); self.axes=self.fig.subplots(3,2)
        self.canvas=FigureCanvasTkAgg(self.fig,master=right); self.canvas.get_tk_widget().pack(fill='both',expand=True)
        lf=ttk.LabelFrame(lower,text='逐轮数据（横向滚动可查看参数）'); rf=ttk.LabelFrame(lower,text='Fluent 实时日志'); lower.add(lf,weight=3); lower.add(rf,weight=2)
        cols=('id','phase','state','单元数 N','Quality score','Qmean','Smean','Q5','S95','invalid',*self.names)
        self.table=ttk.Treeview(lf,columns=cols,show='headings',height=14)
        for c in cols: self.table.heading(c,text=c); self.table.column(c,width=105 if c in ('state','单元数 N') else 76,anchor='center',stretch=False)
        sy=ttk.Scrollbar(lf,command=self.table.yview); sx=ttk.Scrollbar(lf,orient='horizontal',command=self.table.xview); self.table.configure(yscrollcommand=sy.set,xscrollcommand=sx.set)
        sx.pack(side='bottom',fill='x'); sy.pack(side='right',fill='y'); self.table.pack(side='left',fill='both',expand=True)
        self.table.tag_configure('ok',foreground='#137450'); self.table.tag_configure('bad',foreground='#ad3939')
        self.logbox=tk.Text(rf,height=15,wrap='word',state='disabled'); sy=ttk.Scrollbar(rf,command=self.logbox.yview); self.logbox.configure(yscrollcommand=sy.set); sy.pack(side='right',fill='y'); self.logbox.pack(fill='both',expand=True)
        main.pack(fill='x')
        lower.pack(fill='x', pady=(8,0))
        viewport.pack(fill='both', expand=True, padx=8, pady=(0,8))
        self.window.bind('<MouseWheel>', self.scroll_page)
        self.draw_curves()
        self.engine=CompactEngine(app.source,rules,bounds,settings,folder,self.notify,self.stop,self.pause,lhs,bo,limits)
        self.run_log = logging.Logger("mesh_optimizer", level=logging.INFO)
        self.log_file = logging.FileHandler(folder / "run.log", mode="w", encoding="utf-8")
        self.log_file.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(threadName)s %(message)s"))
        self.run_log.addHandler(self.log_file)
        self.run_log.info("开始寻优 PID=%s 模型=%s LHS=%s BO=%s 设置=%s 范围=%s 规则=%s 约束=%s",
                          os.getpid(), app.source, lhs, bo, settings, bounds, rules, limits)
        self.window.after(100,self.poll); Thread(target=self.run,daemon=True).start()
    def scroll_page(self, event):
        if event.state & 0x0004:
            return
        widget = event.widget
        while widget is not None:
            if isinstance(widget, (tk.Text, ttk.Treeview, ttk.Scrollbar)):
                return
            if widget in (self.page, self.scroll_canvas):
                steps = max(1, abs(event.delta)//120) * 3
                self.scroll_canvas.yview_scroll(steps if event.delta < 0 else -steps, 'units')
                return 'break'
            widget = widget.master

    def notify(self,k,v):
        if k in ("log", "status", "finished"):
            self.run_log.info("%s %s", k, v)
        elif k == "sample":
            self.run_log.info("候选结果 %s", v[0])
        self.events.put((k,v))
    def run(self):
        try:
            self.engine.reuse_session=True
            self.engine.session=self.app.session
            self.app.session=None
            if self.engine.session is not None:self.engine.session.log=self.engine.log
            self.engine.run()
        except Exception as exc:
            self.run_log.exception("寻优初始化失败")
            self.notify('finished',dict(reason='初始化异常：'+str(exc),best=None,seconds=0,calls=0,warnings=[]))
        finally:
            self.app.session=self.engine.session
            self.engine.session=None
            if self.app.session is not None:
                self.app.session.log=lambda line:self.app.events.put(("log",line))
    def do_pause(self):
        self.run_log.info("请求暂停")
        self.pause.set(); self.pause_btn.configure(state='disabled'); self.resume_btn.configure(state='normal'); self.status.set('当前候选完成后暂停。')
    def do_resume(self):
        self.run_log.info("继续寻优")
        self.pause.clear(); self.pause_btn.configure(state='normal'); self.resume_btn.configure(state='disabled'); self.status.set('继续寻优')
    def do_stop(self):
        if self.finished or self.stop.is_set(): return
        if not messagebox.askyesno('人工结束','完成当前候选后停止，保存最佳网格和图像并显示报告？',parent=self.window): return
        self.run_log.info("请求结束并生成报告")
        self.stop.set(); self.pause.clear(); self.status.set('已请求结束，当前轮完成后生效。')
        for b in (self.pause_btn,self.resume_btn,self.stop_btn): b.configure(state='disabled')
    def open_folder(self):
        if os.name=='nt': os.startfile(str(self.folder))
        else: messagebox.showinfo('结果路径',str(self.folder),parent=self.window)
    def section(self):
        if self.preview_path and self.preview_path.is_file(): SectionDialog(self.window,self.preview_path,list(self.mesh.boxes))
    def close(self):
        if not self.finished: self.do_stop(); return
        self.run_log.removeHandler(self.log_file)
        self.log_file.close()
        if hasattr(self.engine,'temp_owner'): self.engine.temp_owner.cleanup()
        self.window.destroy(); self.app.optimization_window=None
    def poll(self):
        refresh=False; lines=[]; result=None
        for _ in range(1000):
            try: event,v=self.events.get_nowait()
            except Empty: break
            if event=='log': lines.append(v)
            elif event=='status' and not self.stop.is_set(): self.status.set(v)
            elif event=='round': self.round_progress['value']=v[0]; self.round_status.set(v[1])
            elif event=='design': self.design=v
            elif event=='preview':
                scene,label,path=v; self.meshnote.set(label); self.preview_path=path; self.section_btn.configure(state='normal' if path else 'disabled')
                if scene is None: self.mesh.clear()
                else:
                    try: self.mesh.set_scene(scene,True)
                    except Exception as exc: self.meshnote.set(label+'：'+str(exc)); self.mesh.clear()
            elif event=='sample':
                r,self.best=v; self.rows.append(r); refresh=True; self.progress['value']=len(self.rows)
                n=sum(z['phase']=='LHS' for z in self.rows); best=f"{self.best['cells']:,}" if self.best else '无合格解'
                self.summary.set(f'LHS {n}/{self.lhs} · BO {len(self.rows)-n}/{self.bo} · 当前推荐 {best}')
                def fmt(k):
                    x=r.get(k); return '—' if x is None else f'{x:.5g}' if isinstance(x,float) else str(x)
                follow = self.table.yview()[1] == 1
                tag = () if r['status'] == 'cad_import_error' else ('ok' if r['feasible'] else 'bad',)
                state = 'CAD 导入中止' if r['status'] == 'cad_import_error' else r['status']
                self.table.insert('','end',values=(r['index'],r['phase'],state,fmt('cells'),fmt('quality_score'),fmt('Q_mean'),fmt('S_mean'),fmt('Q5'),fmt('S95'),fmt('N_invalid'),*[f'{x:.5g}' for x in r['x']]),tags=tag)
                if follow:
                    self.table.yview_moveto(1)
                self.metrics.set(' | '.join(k+' '+fmt(k) for k in self.limits))
            elif event=='finished': result=v
        if lines:
            follow = self.logbox.yview()[1] == 1
            self.logbox.configure(state='normal')
            self.logbox.insert('end','\n'.join(lines)+'\n')
            if follow:
                self.logbox.see('end')
            self.logbox.configure(state='disabled')
        if refresh: self.draw_curves()
        if result is not None: self.finish(result)
        if not self.finished: self.window.after(100,self.poll)
    def draw_curves(self):
        ax=self.axes.ravel(); xs=[r['index'] for r in self.rows]
        for a in ax: a.clear(); a.grid(alpha=.2); a.set_xlabel('Candidate'); a.axvline(self.lhs+.5,color='gray',ls=':',lw=1)
        ax[0].set_title('Cell count / convergence')
        if xs:
            ns=[r.get('cells') if r.get('cells') is not None else np.nan for r in self.rows]; ax[0].scatter(xs,ns,c=['#258260' if r['feasible'] else '#b75a44' for r in self.rows],s=16,label='Evaluations')
            best=math.inf; running=[]
            for r in self.rows:
                if r['feasible']: best=min(best,r['cells'])
                running.append(best if math.isfinite(best) else np.nan)
            ax[0].step(xs,running,where='post',label='Best feasible'); ax[0].legend(fontsize=7)
        for a,k in zip(ax[1:5],('Q_mean','S_mean','Q5','S95')):
            a.set_title(k); a.axhline(self.limits[k],color='#b75a44',ls='--'); a.plot(xs,[r.get(k) if r.get(k) is not None else np.nan for r in self.rows],'.-',ms=4); a.set_ylim(0,1.02)
        ax[5].clear(); self.draw_pareto(ax[5])
        self.canvas.draw_idle()
    def draw_pareto(self, ax):
        ax.set(title='Mesh Pareto frontier',xlabel='Cell count (lower is better)',ylabel='Quality score (higher is better)')
        ax.grid(alpha=.2)
        accepted=[r for r in self.rows if r.get('quality_score') is not None]
        front=pareto_front(accepted)
        if not front:
            ax.text(.5,.5,'No feasible candidate',ha='center',transform=ax.transAxes)
            return
        ax.scatter([r['cells'] for r in accepted],[r['quality_score'] for r in accepted],s=15,color='#a7b3bc')
        ax.plot([r['cells'] for r in front],[r['quality_score'] for r in front],'o-',color='#258260',ms=4,label='Observed Pareto front')
        floor=(1-self.settings['max_quality_loss'])*front[-1]['quality_score']
        ax.axhline(floor,ls=':',color='gray',label='Quality cutoff')
        for item,label,marker,color in ((front[0],'Fewest cells','v','#245aaa'),
                                       (front[-1],'Highest score','s','#ad3939'),
                                       (choose_compromise(front,self.settings['max_quality_loss']),'Recommended','*','#f08c00')):
            ax.scatter(item['cells'],item['quality_score'],marker=marker,facecolors='none',
                       edgecolors=color,s=95 if marker=='*' else 48,label=f"{label} #{item['index']}")
        ax.legend(fontsize=7)

    def save_figures(self,result):
        from matplotlib.figure import Figure
        from matplotlib.backends.backend_agg import FigureCanvasAgg
        front=pareto_front(self.rows); front_ids={r['index'] for r in front}
        fields=['index','phase','status','feasible','cells','quality_score','Q_mean','S_mean','Q5','S95',
                'Q_min','S_max','N_invalid','check_state','minimum_volume','Q5_upper','S95_lower',
                'attempts','seconds','resolution_check','box_spans_mm','error']
        with (self.folder/'candidates.csv').open('w',encoding='utf-8-sig',newline='') as file:
            writer=csv.DictWriter(file,fieldnames=[*fields,'pareto','recommended','score_per_cell','mesh',*self.names])
            writer.writeheader()
            for row in self.rows:
                key=row['index']; score=row.get('quality_score')
                writer.writerow({**{k:row.get(k) for k in fields},**dict(zip(self.names,row['x'])),
                                 'pareto':key in front_ids,'recommended':bool(self.best and self.best['index']==key),
                                 'score_per_cell':score/row['cells'] if score is not None else None,
                                 'mesh':f'pareto_meshes/candidate_{key:04d}/volume.msh.h5' if key in front_ids else ''})
        self.draw_curves(); self.fig.savefig(self.folder/'optimization_curves.png',dpi=160)
        def fignew(size):
            f=Figure(figsize=size,layout='constrained'); FigureCanvasAgg(f); return f
        f=fignew((8,5)); self.draw_pareto(f.subplots()); f.savefig(self.folder/'pareto_front.png',dpi=160)
        if self.design is not None:
            d=np.asarray(self.design); n=len(self.names)
            # For many BOIs, plot normalized LHS samples as parallel coordinates (avoids n² plots).
            f=fignew((max(8,min(22,n*1.15)),5)); a=f.subplots(); b=self.bounds
            for v in d: a.plot(range(n),(v-b[:,0])/(b[:,1]-b[:,0]),alpha=.35,lw=.8)
            a.set_xticks(range(n),self.names,rotation=35); a.set_ylabel('Normalized bounds'); a.set_ylim(0,1); a.set_title(f'LHS design ({len(d)} samples)'); f.savefig(self.folder/'lhs_distribution.png',dpi=160)
        f=fignew((max(8,min(22,len(self.names)*1.15)),5)); a=f.subplots(); b=self.bounds
        for r in self.rows: a.plot(range(len(self.names)),(np.asarray(r['x'])-b[:,0])/(b[:,1]-b[:,0]),alpha=.35,color='#258260' if r['feasible'] else '#b75a44')
        if self.best: a.plot(range(len(self.names)),(np.asarray(self.best['x'])-b[:,0])/(b[:,1]-b[:,0]),lw=2.5,color='#245aaa',label='Recommended'); a.legend()
        a.set_xticks(range(len(self.names)),self.names,rotation=35); a.set_ylim(0,1); a.set_ylabel('Normalized bounds'); a.set_title('Candidate parameter profiles'); f.savefig(self.folder/'parameter_profiles.png',dpi=160)
        if self.engine.best_quality:
            f=fignew((10,4)); axs=f.subplots(1,2)
            for a,k,label,limit in zip(axs,('orth','skew'),('Orthogonal quality','Skewness'),('Q5','S95')):
                hist=self.engine.best_quality['metrics'].get(k,{}).get('histogram')
                if hist: a.bar(np.arange(100)/100,np.array(hist)*100/sum(hist),width=.01,align='edge'); a.axvline(self.limits[limit],ls='--',color='#b75a44')
                a.set(xlim=(0,1),title=label,xlabel='Quality',ylabel='Cells (%)')
            f.savefig(self.folder/'best_quality_distribution.png',dpi=160)
        # Summarize the selected compromise and the actual run.
        cad_stopped = result['reason'].startswith('CAD 导入中止')
        status = 'CAD import stopped' if cad_stopped else 'User stop' if self.stop.is_set() else 'Finished'
        lines=[f'Status: {status}', f'LHS / BO: {sum(r["phase"]=="LHS" for r in self.rows)} / {sum(r["phase"]=="BO" for r in self.rows)}',f'Calls: {result["calls"]}   Time: {result["seconds"]:.1f} s',f'Feasible: {sum(r["feasible"] for r in self.rows)} / {len(self.rows)}']
        if self.best:
            lines += [f'Best candidate: {self.best["index"]}   Cells: {self.best["cells"]:,}']+[f'{k}: {self.best[k]:.6g} (limit {v:g})' for k,v in self.limits.items()]+[f'{k}: {v:.6g} mm' for k,v in zip(self.names,self.best['x'])]
            lines += [f'Quality score: {self.best["quality_score"]:.6f}; Q/N: {self.best["quality_score"]/self.best["cells"]:.6g}; loss cap: {self.settings["max_quality_loss"]:.1%}',f'Native WFT: {(self.folder/"volume.wft").is_file()}',f'Native workflow data: {(self.folder/"volume_workflow_files").is_dir()}']
        else: lines+=['No feasible mesh found; no mesh exported.']
        reason=result['reason']
        reason_en=('User requested stop' if reason=='人工结束' else 'Budget reached' if reason=='达到计算预算' else
                    'CAD import stopped (see candidates.csv)' if cad_stopped else
                    'Incomplete quality statistics' if reason.startswith('连续3组') else 'Execution error (see GUI log)')
        lines += [f'Stop reason: {reason_en}', f'Fill: {self.settings["fill"]}   Processes: {self.settings["processes"]}',
                  f'BL layers: {self.settings["volume"]["layers"]}; rate {self.settings["volume"]["rate"]}; transition {self.settings["volume"]["transition"]}',
                  f'Buffer: {self.settings["volume"]["buffer_layers"]}; peel: {self.settings["volume"]["peel_layers"]}; parallel: {self.settings["volume"]["parallel"]}',
                  f'Surface growth: {self.settings["surface_growth"]}; {self.settings["surface_controls"]}',
                  'Bounds (mm): '+', '.join(f'{k}: {v[0]:g}-{v[1]:g}' for k,v in zip(self.names,self.bounds)),
                  'Quality limits: '+', '.join(f'{k}={v:g}' for k,v in self.limits.items()),
                  'Best observed feasible candidate, not proven globally optimal.']
        for i,rule in enumerate(self.rules,1):
            if rule['kind']=='box':
                lines.append(f'local_{i}: box '+str([round(v*1000,5) for v in rule['low']])+' to '+str([round(v*1000,5) for v in rule['high']]))
            else: lines.append(f'local_{i}: original rule {rule["original_volume_index"]}, type {rule["kind"]}')
        import textwrap
        lines=[part for line in lines for part in textwrap.wrap(line,width=95) or ['']]
        f=fignew((10,max(4,len(lines)*.29))); f.text(.04,.97,'Optimization summary\n\n'+'\n'.join(lines),va='top',fontsize=11,family='monospace'); f.savefig(self.folder/'optimization_summary.png',dpi=160)
    def finish(self,result):
        self.finished=True; self.best=result.get('best'); self.status.set(result['reason'])
        for b in (self.pause_btn,self.resume_btn,self.stop_btn): b.configure(state='disabled')
        try: self.save_figures(result)
        except Exception as exc:
            self.run_log.exception("保存报告失败")
            messagebox.showwarning('图像保存',str(exc),parent=self.window)
        self.app.busy=False; self.app.stage=1 if self.app.source else 0; self.app.dirty=True; self.app.quality=None; self.app.volume_preview=None; self.app.history=[]; self.app.prepared=None; self.app.set_buttons()
        cad_stopped = result['reason'].startswith('CAD 导入中止')
        self.app.status.set('优化结束：'+result['reason'])
        self.app.cell_total.set('最优网格已保存' if self.best else 'CAD 导入中止' if cad_stopped else '没有合格网格')
        mesh_detail = (f"当前最佳：第{self.best['index']}组，{self.best['cells']:,}个单元" if self.best else
                       '本次已评估候选中暂无可导出的网格。' if cad_stopped else '没有找到合格解，不保存不合格网格。')
        detail=result['reason']+'\n'+mesh_detail+'\n'+str(self.folder)
        if result.get('series'): detail+='\n\n粗/中/细/更细：'+result['series']
        if result.get('warnings'): detail+='\n工作流警告：\n'+'\n'.join(result['warnings'])
        messagebox.showinfo('寻优报告',detail,parent=self.window)


class OptimizingMeshingApp(MeshingApp):
    def __init__(self,root):
        self.optimization_window=None; super().__init__(root)
        root.title('Fluent 24.1 网格寻优与四档网格生成')
        for card in self.manual_cards:
            card.pack_forget()
        for button in (self.back_button,self.save_button,self.compare_button):
            button.pack_forget()

        sidebar = self.controls_sidebar
        rule_card = ttk.LabelFrame(sidebar,text="01  局部加密规则",padding=9)
        rule_card.pack(fill="x",pady=(0,8))
        self.rules_button = ttk.Button(rule_card,textvariable=self.rules_label,
                                       command=lambda:RefinementDialog(self))
        self.rules_button.pack(fill="x")
        ttk.Label(rule_card,text="在模型上选面并预览加密盒。",wraplength=213,
                  style="VUCard.TLabel").pack(anchor="w",pady=(6,0))
        search_card = ttk.LabelFrame(sidebar,text="02  网格寻优",padding=9)
        search_card.pack(fill="x")
        self.opt_button = ttk.Button(search_card,text="配置并自动寻优…",style="VUPrimary.TButton",
                                     command=self.configure_optimization)
        self.opt_button.pack(fill="x")
        ttk.Label(search_card,text="设置寻优范围和质量约束后，由 Fluent 批量生成并筛选候选网格。",
                  wraplength=213,style="VUCard.TLabel").pack(anchor="w",pady=(6,0))
        self.set_buttons()

    def set_buttons(self):
        super().set_buttons()
        if hasattr(self,'opt_button'):
            self.opt_button.configure(state='normal' if self.source and self.stage==1 and not self.busy else 'disabled')
    def close(self):
        if self.optimization_window:
            if not self.optimization_window.finished: self.optimization_window.do_stop(); return
            self.optimization_window.close()
        super().close()
    def configure_optimization(self):
        if self.optimization_window:
            if not self.optimization_window.finished: self.optimization_window.window.lift(); return
            self.optimization_window.close()
        try: import scipy,sklearn,matplotlib
        except ImportError: messagebox.showerror('缺少依赖','python -m pip install numpy pillow scipy scikit-learn matplotlib',parent=self.root); return
        rules=copy.deepcopy(self.rules)
        win=tk.Toplevel(self.root); win.title('按 Fluent 工作流配置寻优'); win.geometry('950x720'); win.transient(self.root); win.grab_set()
        _vu_title(win, '配置网格寻优', '沿 Fluent 工作流选择网格参数和优化约束', '参数设置')
        nb=ttk.Notebook(win); nb.pack(fill='both',expand=True,padx=10,pady=(4,10))
        pages=[]
        for name in ('1 导入几何','2 局部加密','3 表面网格','4 描述几何','5 边界与区域','6 边界层','7 体网格','8 优化设置'):
            f=ttk.Frame(nb,padding=12); nb.add(f,text=name); pages.append(f)
        imp,loc,surf,desc,reg,bl,vol,opt=pages
        vars=add_detail_fields((imp,surf,bl,vol),self.detail)
        ttk.Label(imp,text='几何：'+str(self.source),wraplength=820).grid(row=2,columnspan=2,sticky='w',pady=12)
        ttk.Label(imp,text='CAD / Single File / 3D / Double Precision / 内部统一以 m 传入 Fluent，界面尺寸 mm。').grid(row=3,columnspan=2,sticky='w')
        ttk.Label(desc,text='Geometry Type：仅流体区域，无空隙（Only fluid regions with no voids）\n不做封口或抽取；本程序限定已封闭流体域，不适用于流固混合。',justify='left').pack(anchor='w')
        ttk.Label(reg,text='Update Boundaries → Update Regions\n沿用 Fluent 根据 CAD 标签自动识别的边界与区域，日志输出实际 Arguments 状态。\n入口、出口、壁面名称应预先在 CAD 中定义。',justify='left').pack(anchor='w')
        # Local mapping: every rule gets a range, then explicit one-to-one selection. Scroll for large models.
        ttk.Label(loc,text=f'当前 {len(rules)} 条局部规则，可为零；每条规则的空间范围和增长率在优化中固定。').pack(anchor='w')
        can=tk.Canvas(loc,highlightthickness=0); sb=ttk.Scrollbar(loc,orient='vertical',command=can.yview); can.configure(yscrollcommand=sb.set); sb.pack(side='right',fill='y'); can.pack(fill='both',expand=True)
        grid=ttk.Frame(can); item=can.create_window((0,0),window=grid,anchor='nw'); grid.bind('<Configure>',lambda e:can.configure(scrollregion=can.bbox('all'))); can.bind('<Configure>',lambda e:can.itemconfigure(item,width=e.width))
        choices=[f'{i+1}: {describe_rule(r)}' for i,r in enumerate(rules)]
        fields=[]; maps=[]; box_caps={}
        for j,label in enumerate(('变量','下限 mm','上限 mm')): ttk.Label(grid,text=label).grid(row=0,column=j,padx=6,pady=4,sticky='w')
        for i,r in enumerate(rules):
            # Seed generic default range from the rule's current target, with project-friendly 0.2–0.5 for typical boxes.
            size=float(r['size'])*1000; lo=max(.2,size*.4); hi=max(lo+.05,size);
            a=tk.StringVar(value=f'{lo:.6g}'); b=tk.StringVar(value=f'{hi:.6g}'); fields.append((a,b))
            ttk.Label(grid,text=f'局部加密 {i+1}').grid(row=i+1,column=0,sticky='w',padx=6); ttk.Entry(grid,textvariable=a,width=12).grid(row=i+1,column=1,padx=5,pady=3); ttk.Entry(grid,textvariable=b,width=12).grid(row=i+1,column=2,padx=5,pady=3)
        ttk.Label(grid,text='确认变量对应的实际局部加密对象（不得重复）').grid(row=len(rules)+2,column=0,columnspan=3,sticky='w',pady=10)
        for i,r in enumerate(rules):
            v=tk.StringVar(value=''); maps.append(v); ttk.Label(grid,text=f'局部加密 {i+1}').grid(row=len(rules)+3+i,column=0,sticky='w',padx=6)
            ttk.Combobox(grid,textvariable=v,values=choices,state='readonly',width=65).grid(row=len(rules)+3+i,column=1,columnspan=2,sticky='ew',pady=3)
        caprow=2*len(rules)+4
        ttk.Label(grid,text='可选：按原始盒状规则设置实际单元最大轴向跨度（mm），留空不检查').grid(row=caprow,columnspan=3,sticky='w',pady=8)
        for i, rule in enumerate(rules):
            if rule['kind']=='box':
                caprow+=1
                box_caps[i]=tk.StringVar()
                ttk.Label(grid,text=f'原始规则 {i+1} 上限 [mm]').grid(row=caprow,column=0,sticky='w')
                ttk.Entry(grid,textvariable=box_caps[i],width=12).grid(row=caprow,column=1,sticky='w')
        if not rules: ttk.Label(grid,text='无局部规则：直接寻优全局尺寸。').grid(row=1,columnspan=3,sticky='w')
        def rangefield(parent,row,label,lo,hi):
            ttk.Label(parent,text=label).grid(row=row,column=0,sticky='w',padx=6,pady=4)
            a=tk.StringVar(value=str(lo)); b=tk.StringVar(value=str(hi)); fr=ttk.Frame(parent); fr.grid(row=row,column=1,sticky='w')
            ttk.Entry(fr,textvariable=a,width=12).pack(side='left'); ttk.Label(fr,text=' 至 ').pack(side='left'); ttk.Entry(fr,textvariable=b,width=12).pack(side='left'); return a,b
        hmin=rangefield(surf,5,'Minimum Size [mm]',.10,.20); hmax=rangefield(surf,6,'Maximum Size [mm]',1.0,2.0)
        grow=setting_field(surf,7,'Growth Rate',self.fields['growth'].get())
        ttk.Label(surf,text='其他高级选项采用 Fluent 默认值；不参与优化。').grid(row=8,columnspan=2,sticky='w',pady=10)
        layer=setting_field(bl,2,'Number of Layers (0 = No)',self.fields['layers'].get()); rate=setting_field(bl,3,'Growth Rate',self.fields['rate'].get())
        ttk.Label(bl,text='Offset Method: smooth-transition\nAdd in: fluid-regions\nGrow on: only-walls',justify='left').grid(row=4,columnspan=2,sticky='w',pady=12)
        fill=setting_field(vol,7,'Fill With',self.fields['fill'].get(),VOLUME_FILL_CHOICES)
        hexrange=rangefield(vol,8,'Hexcore Max Cell Length [mm] 优化范围',.8,1.6)
        ttk.Label(vol,text='Hexcore / Poly-Hexcore：体网格最小长度与表面最小尺寸关联；最大长度独立优化。\nBuffer / Peel 固定；其余类型使用固定体网格最大长度及增长率。',justify='left',wraplength=820).grid(row=9,columnspan=2,sticky='w',pady=9)
        lhs=setting_field(opt,0,'LHS 样本数',20); bo=setting_field(opt,1,'BO 最大次数',20)
        ttk.Label(opt,text='BO按配置次数运行（保留异常与人工停止）；同时输出单元数、质量分与帕累托前沿。\n原约束：Qmean≥0.75，Smean≤0.30，Q5≥0.25，S95≤0.75，Ninvalid=0。',justify='left').grid(row=2,columnspan=2,sticky='w',pady=8)
        stricter=tk.BooleanVar(value=False)
        ttk.Checkbutton(opt,text='可选：质量不得低于自定义参考网格指标（在原约束基础上收紧）',variable=stricter).grid(row=3,columnspan=2,sticky='w',pady=5)
        max_loss=setting_field(opt,9,'允许质量分下降 (%)',10)
        refine=setting_field(opt,10,'四档名义线性细化比',DEFAULT_REFINEMENT_RATIO)
        ttk.Label(opt,text='优化完成后用最少单元的合格候选做粗网格；中、细、更细三档不再参与 BO。').grid(row=11,columnspan=2,sticky='w',pady=5)
        refs={};
        for i,k in enumerate(('Q_mean','S_mean','Q5','S95'),4): refs[k]=setting_field(opt,i,'参考 '+k,LIMITS[k])
        ttk.Label(opt,text='参考模式须输入当前模型的实测质量；不自动将其他模型数据作为参考。\n保存帕累托网格、推荐网格、逐组CSV与图像；不支持关闭后断点续跑。',justify='left').grid(row=8,columnspan=2,sticky='w',pady=8)

        measured = None

        def preview_recommendation(info, warning=""):
            assignments = [choices.index(var.get()) if var.get() in choices else None for var in maps]
            assigned = [index for index in assignments if index is not None]
            if len(assigned) != len(set(assigned)):
                messagebox.showwarning("尺寸推荐", "各局部变量请对应不同的加密规则。", parent=win)
                return
            free = iter(sorted(set(range(len(rules))) - set(assigned)))
            order = [next(free) if index is None else index for index in assignments]
            target = tk.Toplevel(win)
            target.title("按流体域尺寸推荐网格范围")
            target.transient(win)
            target.geometry("900x560")
            target.minsize(690, 480)
            target.grab_set()

            def close_recommendation():
                target.destroy()
                win.grab_set()

            target.protocol("WM_DELETE_WINDOW", close_recommendation)
            header = ttk.Frame(target, padding=12)
            header.pack(fill="x")
            ttk.Label(header, text=warning or "已识别的几何尺寸可修正。空白表示需要手动测量或确认。",
                      wraplength=820).pack(anchor="w", pady=(0, 6))
            readings = ttk.Frame(header)
            readings.pack(fill="x")
            dimensions = {}
            for row, (key, name) in enumerate((("gas", "进气孔内径"), ("throat", "喉径 / 窄通道尺寸"),
                                               ("pipe", "主管内径 / 宽流道尺寸"))):
                value, source = info["features"].get(key, (None, "待确认"))
                field = tk.StringVar(value="" if value is None else f"{value:.6g}")
                dimensions[key] = field
                ttk.Label(readings, text=name + "（mm）").grid(row=row, column=0, padx=(0, 8), sticky="w")
                ttk.Entry(readings, textvariable=field, width=12).grid(row=row, column=1, padx=5, pady=2)
                ttk.Label(readings, text=source).grid(row=row, column=2, padx=8, sticky="w")

            body = ttk.Frame(target, padding=(12, 0, 12, 0))
            body.pack(fill="both", expand=True)
            canvas = tk.Canvas(body, highlightthickness=0)
            scrollbar = ttk.Scrollbar(body, orient="vertical", command=canvas.yview)
            canvas.configure(yscrollcommand=scrollbar.set)
            scrollbar.pack(side="right", fill="y")
            canvas.pack(side="left", fill="both", expand=True)
            grid = ttk.Frame(canvas)
            item = canvas.create_window((0, 0), window=grid, anchor="nw")
            grid.bind("<Configure>", lambda _: canvas.configure(scrollregion=canvas.bbox("all")))
            canvas.bind("<Configure>", lambda event: canvas.itemconfigure(item, width=event.width))
            grid.columnconfigure(0, weight=1)
            ttk.Label(grid, text="局部加密对象").grid(row=0, column=0, sticky="w")
            ttk.Label(grid, text="推荐依据（可改）").grid(row=0, column=1, padx=5)
            ttk.Label(grid, text="特征尺寸覆盖值（mm）").grid(row=0, column=2, padx=5)
            options = ("保持当前范围", *FEATURE_ROLES)
            rows = []
            for row, index in enumerate(order, 1):
                role, manual_length = guess_sizing_role(info, rules[index])
                basis = tk.StringVar(value=options[0] if role is None else FEATURE_ROLES[role])
                override = tk.StringVar(value="" if manual_length is None else f"{manual_length:.6g}")
                rows.append((basis, override))
                ttk.Label(grid, text=choices[index], wraplength=430).grid(row=row, column=0, sticky="w", pady=3)
                ttk.Combobox(grid, textvariable=basis, values=options, width=23, state="readonly"
                             ).grid(row=row, column=1, padx=5, pady=3)
                ttk.Entry(grid, textvariable=override, width=14).grid(row=row, column=2, padx=5)

            def apply_recommendation():
                try:
                    features = {key: float(var.get()) for key, var in dimensions.items() if var.get().strip()}
                    if not features:
                        raise ValueError("请至少填写一个有效的几何特征尺寸。")
                    specs = []
                    for (basis, override), (lower, upper) in zip(rows, fields):
                        role = FEATURE_ROLES.index(basis.get()) if basis.get() in FEATURE_ROLES else None
                        manual = float(override.get()) if role is not None and override.get().strip() else None
                        if role == 4 and manual is None:
                            raise ValueError("选择“自定义尺度”时，请填写这一行的特征尺寸。")
                        if manual is not None and not 0 < manual < math.inf:
                            raise ValueError("局部特征尺寸必须为有限的正数。")
                        specs.append((role, manual, (float(lower.get()), float(upper.get()))))
                    if any(not 0 < length < math.inf for length in features.values()):
                        raise ValueError("几何特征尺寸必须为有限的正数。")
                    feature_keys = ("gas", "throat", "throat", "pipe")
                    for role, manual, _ in specs:
                        if role is not None and role < 4 and manual is None and feature_keys[role] not in features:
                            raise ValueError(FEATURE_ROLES[role] + "缺少特征尺寸，请填写尺寸或保留该行原范围。")
                    bounds = recommended_size_bounds(features, specs, True,
                                                     tuple(float(var.get()) for var in hmax),
                                                     tuple(float(var.get()) for var in hexrange))
                except ValueError as error:
                    messagebox.showwarning("尺寸推荐", str(error), parent=target)
                    return
                for (lower, upper), (minimum, maximum) in zip((hmin, hmax, *fields, hexrange), bounds):
                    lower.set(f"{minimum:.8g}")
                    upper.set(f"{maximum:.8g}")
                for var, index in zip(maps, order):
                    var.set(choices[index])
                recommendation_status.set("推荐范围已填入局部加密、表面网格和体网格页，可逐项修改。")
                close_recommendation()

            footer = ttk.Frame(target, padding=12)
            footer.pack(fill="x")
            ttk.Label(footer, text="覆盖值只用于本行。加密盒的大小决定覆盖区域，目标尺寸按所选流道特征计算。",
                      wraplength=590).pack(side="left", fill="x", expand=True)
            ttk.Button(footer, text="填入推荐范围", command=apply_recommendation).pack(side="right")

        def measure_for_recommendation():
            nonlocal measured
            if measured is not None:
                preview_recommendation(measured)
                return
            source = self.source
            preview = self.session.folder / "geometry-preview.msh" if self.session else None
            result = Queue()
            recommendation_button.configure(state="disabled")
            recommendation_status.set("正在从 SpaceClaim 读取端面和截面尺寸…")

            def work():
                try:
                    with TemporaryDirectory(prefix="fluent_sizing_") as folder:
                        info = measure_sizing_geometry(read_refinement_faces(source, Path(folder)))
                    result.put((info, ""))
                except Exception as error:
                    if preview is not None and preview.is_file():
                        try:
                            info = preview_sizing_geometry(preview)
                        except Exception:
                            pass
                        else:
                            if info["features"]:
                                result.put((info, "尺寸根据 Fluent 的导入几何预览估算，请核对后应用。"))
                                return
                    result.put((None, str(error)))

            def poll():
                nonlocal measured
                try:
                    info, warning = result.get_nowait()
                except Empty:
                    win.after(120, poll)
                    return
                recommendation_button.configure(state="normal")
                recommendation_status.set("")
                if info is not None:
                    measured = info
                else:
                    info = dict(features={}, faces={}, groups={}, bodies=[], openings={}, profile=None)
                    warning = "自动测量未完成，可手填特征尺寸。 " + warning
                preview_recommendation(info, warning)

            Thread(target=work, daemon=True).start()
            win.after(120, poll)

        def start():
            try:
                d=read_details(vars); layers=int(layer.get()); r=float(rate.get()); growth=float(grow.get()); n=int(lhs.get()); m=int(bo.get()); ft=fill.get()
                if not (0<=layers<=100 and 1<=r<=3 and 1<=growth<=3 and 2<=n<=10000 and 0<=m<=10000 and ft in VOLUME_FILL_CHOICES): raise ValueError('层数、增长率、网格类型或采样次数无效。')
                if any(v.get() not in choices for v in maps): raise ValueError('请逐项确认局部变量的实际对应关系。')
                for i,value in box_caps.items():
                    cap=float(value.get()) if value.get().strip() else None
                    if cap is not None and (not math.isfinite(cap) or cap<=0):
                        raise ValueError('关键区实际单元尺寸上限必须是正数（mm）。')
                    rules[i]['max_span_mm']=cap
                if not any(r.get('max_span_mm') is not None for r in rules):
                    if not messagebox.askyesno('未设置分辨率门槛','本次不检查关键区实际单元尺寸。仍要只按网格形状和数量筛选吗？',parent=win):
                        return
                loss=float(max_loss.get())
                ratio=float(refine.get())
                if not math.isfinite(ratio) or not 1 < ratio <= 2: raise ValueError('名义线性细化比须大于 1 且不超过 2。')
                if not 0<=loss<=100: raise ValueError('允许的质量分降幅须介于0和100%。')
                mapped=map_rules(rules,[choices.index(v.get()) for v in maps]); hv=ft in HEX_FILLS
                bounds=validate_bounds([[float(a.get()),float(b.get())] for a,b in [hmin,hmax,*fields,*([hexrange] if hv else [])]],len(mapped),hv)
                lim=dict(LIMITS)
                if stricter.get():
                    for k,v in refs.items():
                        val=float(v.get());
                        if not 0<=val<=1: raise ValueError('参考质量需在0～1之间。')
                        lim[k]=max(lim[k],val) if k.startswith('Q') else min(lim[k],val)
                settings=dict(fill=ft,max_quality_loss=loss/100,refinement_ratio=ratio,processes=d['processes'],surface_growth=growth,surface_controls=surface_controls(d),volume=volume_settings(d,ft,layers,r))
            except Exception as exc: messagebox.showwarning('输入检查',str(exc),parent=win); return
            path=filedialog.askdirectory(parent=win,title='选择最优网格及图像保存目录',mustexist=True,initialdir=str(self.source.parent))
            if not path: return
            try:
                folder = create_result_folder(path)
                self.detail=d; self.fields['fill'].set(ft); self.fields['layers'].set(str(layers)); self.fields['rate'].set(str(r)); self.fields['growth'].set(str(growth)); self.busy=True; self.set_buttons()
                self.optimization_window=OptimizationWindow(self,folder,bounds,mapped,settings,n,m,lim)
            except Exception as exc: self.busy=False; self.set_buttons(); messagebox.showerror('启动失败',str(exc),parent=win); return
            win.destroy()
        bar=ttk.Frame(win,padding=8); bar.pack(fill='x')
        recommendation_status = tk.StringVar()
        ttk.Label(win, textvariable=recommendation_status, padding=(8, 0, 8, 6)).pack(fill="x")
        recommendation_button = ttk.Button(bar, text="按几何推荐尺寸…", command=measure_for_recommendation)
        recommendation_button.pack(side="left", padx=(0, 8))
        def move(delta): nb.select(max(0,min(len(pages)-1,nb.index(nb.select())+delta)))
        ttk.Button(bar,text='上一步',command=lambda:move(-1)).pack(side='left'); ttk.Button(bar,text='下一步',command=lambda:move(1)).pack(side='left',padx=8)
        ttk.Button(bar,text='全部配置完成，选择路径并优化',command=start).pack(side='right')


def self_test():
    compile(FLUENT_WORKER,'embedded_worker.py','exec')
    for nlocal in (0,1,3,8):
        for hv in (False,True):
            b=[[.1,.2],[1.,2.]]+[[.2,.5]]*nlocal+([[.8,1.6]] if hv else [])
            design=lhs_samples(b,7,nlocal,hv)
            assert design.shape==(7,2+nlocal+int(hv)) and all(valid_sizes(x,nlocal,hv) for x in design)
            for i in range(len(b)): assert sorted(np.floor((design[:,i]-b[i][0])/(b[i][1]-b[i][0])*7).astype(int))==list(range(7))
    nlocal=3; hv=True; b=np.array([[.1,.2],[1,2]]+[[.2,.5]]*3+[[.8,1.6]]); x=lhs_samples(b,8,nlocal,hv)
    rows=[dict(x=v.tolist(),cells=int(100000/v[1]),Q_mean=.8,S_mean=.22,Q5=.4,S95=.6,check_state='clean',complete=True,feasible=True,status='feasible') for v in x]
    y=next_bo(b,rows,np.random.default_rng(1),LIMITS,nlocal,hv); assert valid_sizes(y,nlocal,hv)
    c=[0]*100;c[30]=5;c[80]=95; assert histogram_quantile(c,.05)==[.3,.31]
    assert parse_histogram('(100 ('+' '.join(map(str,c[::-1]))+'))',100,descending=True)==c
    assert map_rules([dict(kind='box'),dict(kind='body')],[1,0])[0]['kind']=='body'
    try: map_rules([{},{}],[0,0]); raise AssertionError('duplicate mapping accepted')
    except ValueError: pass
    with TemporaryDirectory() as d:
        path=Path(d); src=path/'src'; dst=path/'dst'; src.mkdir(); dst.mkdir(); (src/'volume.msh.h5').write_bytes(b'mesh'); (src/'volume.wft').write_bytes(b'wft'); (src/'volume_workflow_files').mkdir(); (src/'geometry.scdoc').write_bytes(b'cad')
        assert not export_bundle(src,dst); assert {p.name for p in dst.iterdir()}=={'volume.msh.h5','volume.wft','volume_workflow_files'}
    candidates=[
        dict(index=1,cells=70,quality_score=.65,feasible=True),
        dict(index=2,cells=90,quality_score=.75,feasible=True),
        dict(index=3,cells=100,quality_score=.80,feasible=True),
        dict(index=4,cells=95,quality_score=.74,feasible=True),
        dict(index=5,cells=40,quality_score=1.,feasible=False),
    ]
    front=pareto_front(candidates)
    assert [r['index'] for r in front]==[1,2,3]
    assert choose_compromise(front)['index']==2 and choose_compromise(front,.3)['index']==1
    assert choose_compromise(front,0)['index']==3 and choose_compromise([]) is None
    assert mesh_quality_score(LIMITS)==0 and abs(mesh_quality_score(dict(Q_mean=1,S_mean=0,Q5=1,S95=0))-1)<1e-12
    with TemporaryDirectory() as d:
        path=Path(d)/'one.msh'
        path.write_text('(10 (1 1 4 1 3)(0 0 0 0.001 0 0 0 0.002 0 0 0 0.001))\n'
                        '(13 (2 1 4 3 3)(1 2 3 1 0 1 2 4 1 0 2 3 4 1 0 1 3 4 1 0))')
        assert measure_box_cell_spans(path,1,[dict(low=(0,0,0),high=(.002,.003,.002))])==[2.]
    print('SELF TEST PASSED: worker syntax, variable-count LHS, GP-BO, histogram, mapping, compact export')


def find_spaceclaim_for_mesh():
    try:
        root=find_fluent().parents[3]
        path=root/"scdm"/"SpaceClaim.exe"
        version="V"+root.name.lstrip("vV")
        if path.is_file() and (path.parent/("SpaceClaim.Api."+version)).is_dir():
            return path,version
    except FileNotFoundError:
        pass
    return cad.find_spaceclaim()


def main():
    if "--self-test" in sys.argv:
        self_test()
        return 0
    diagnostic="--check-environment" in sys.argv
    root=None
    try:
        exe=find_fluent()
        spaceclaim,_=find_spaceclaim_for_mesh()
        if diagnostic:
            print(f"Python: {sys.executable}\nFluent 24.1: {exe}\nSpaceClaim: {spaceclaim}\nDependencies OK.")
            return 0
        root=tk.Tk()
        OptimizingMeshingApp(root)
        root.mainloop()
        return 0
    except Exception as error:
        if diagnostic:
            print(str(error),file=sys.stderr)
        elif root is not None:
            messagebox.showerror(_BOOT_TITLE,str(error),parent=root)
            root.destroy()
        else:
            _boot_notice(str(error))
        return 1


# ---- Venturi desktop UI (self-contained so this program can be copied alone) ----
def _vu_theme(root):
    from tkinter import ttk

    root.configure(background="#edf4f0")
    style = ttk.Style(root)
    style.theme_use("clam")
    style.configure("TFrame", background="#edf4f0")
    style.configure("VUCard.TFrame", background="#ffffff")
    style.configure("TLabel", background="#edf4f0", foreground="#234137",
                    font=("Microsoft YaHei UI", 9))
    style.configure("VUCard.TLabel", background="#ffffff", foreground="#234137",
                    font=("Microsoft YaHei UI", 9))
    style.configure("VUTitle.TLabel", background="#ffffff", foreground="#183d32",
                    font=("Microsoft YaHei UI", 16, "bold"))
    style.configure("VUStep.TLabel", background="#ffffff", foreground="#21654e",
                    font=("Microsoft YaHei UI", 10, "bold"))
    style.configure("VUSub.TLabel", background="#ffffff", foreground="#4b695e",
                    font=("Microsoft YaHei UI", 9))
    style.configure("TLabelframe", background="#ffffff", bordercolor="#ccdfd5", relief="solid")
    style.configure("TLabelframe.Label", background="#ffffff", foreground="#24634d",
                    font=("Microsoft YaHei UI", 9, "bold"))
    style.configure("TButton", padding=(8, 4), background="#edf5f0", foreground="#214b3c",
                    bordercolor="#c7dbd0", font=("Microsoft YaHei UI", 9))
    style.map("TButton", background=[("active","#dbeee4"),("disabled","#eef2ef")])
    style.configure("VUPrimary.TButton", padding=(9, 5), background="#27745a", foreground="#ffffff",
                    bordercolor="#27745a", font=("Microsoft YaHei UI", 9, "bold"))
    style.map("VUPrimary.TButton", background=[("disabled","#e3ece6"),("active","#1d614c")],
              foreground=[("disabled","#687f73"),("!disabled","#ffffff")])
    style.configure("TEntry", fieldbackground="#f8fbf9", bordercolor="#c7dbd0")
    style.configure("TCombobox", fieldbackground="#f8fbf9", bordercolor="#c7dbd0", arrowsize=12)
    style.map("TCombobox", fieldbackground=[("readonly","#f4f9f6"),("disabled","#ebf1ed")])
    style.configure("TCheckbutton", background="#edf4f0", foreground="#244538", font=("Microsoft YaHei UI", 9))
    style.configure("TRadiobutton", background="#edf4f0", foreground="#244538", font=("Microsoft YaHei UI", 9))
    style.configure("TNotebook", background="#edf4f0", borderwidth=0)
    style.configure("TNotebook.Tab", padding=(9, 6), background="#e1eee7", foreground="#315849")
    style.map("TNotebook.Tab", background=[("selected","#ffffff"),("active","#d6ebe0")],
              foreground=[("selected","#185741")])
    style.configure("Treeview", background="#f8fbf9", fieldbackground="#f8fbf9",
                    foreground="#214338", rowheight=23)
    style.configure("Treeview.Heading", background="#dfeee6", foreground="#244e3e")
    style.map("Treeview", background=[("selected","#c7e8d6")], foreground=[("selected","#15382b")])
    for name in ("Horizontal.TProgressbar","Vertical.TProgressbar"):
        style.configure(name, background="#3a8c70", troughcolor="#deede5", borderwidth=0)
    root.option_add("*Listbox.background","#f6faf8")
    root.option_add("*Listbox.foreground","#214338")
    root.option_add("*Listbox.selectBackground","#cfeadc")
    root.option_add("*Listbox.selectForeground","#173e30")
    root.option_add("*Text.background","#f6faf8")
    root.option_add("*Text.foreground","#233f36")
    root.option_add("*Text.selectBackground","#cfeadc")


def _vu_title(parent, title, subtitle, step):
    from tkinter import ttk

    card = ttk.Frame(parent, style="VUCard.TFrame", padding=(13, 8))
    card.pack(fill="x", padx=10, pady=(9, 5))
    card.columnconfigure(0, weight=1)
    ttk.Label(card, text=title, style="VUTitle.TLabel").grid(row=0, column=0, sticky="w")
    ttk.Label(card, text=subtitle, style="VUSub.TLabel").grid(row=1, column=0, sticky="w", pady=(2,0))
    ttk.Label(card, text=step, style="VUStep.TLabel").grid(row=0, column=1, sticky="e", padx=(12,0))
    return card


def _vu_status(parent, variable, wrap=660, *, side="top"):
    from tkinter import ttk

    card = ttk.Frame(parent, style="VUCard.TFrame", padding=(10, 5))
    card.pack(side=side, fill="x", padx=10, pady=(4, 8))
    label = ttk.Label(card, textvariable=variable, wraplength=wrap, style="VUSub.TLabel")
    label.pack(fill="x")
    card.bind("<Configure>", lambda event: label.configure(wraplength=max(100,event.width-21)))
    return card




if __name__=='__main__': raise SystemExit(main())

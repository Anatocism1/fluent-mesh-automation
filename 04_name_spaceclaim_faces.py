#!/usr/bin/env python
"""选择 STEP、交互命名边界面，并保存 SpaceClaim 文档。"""

from collections import defaultdict
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import NamedTemporaryFile, TemporaryDirectory
from threading import Thread
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from queue import Empty, Queue

import numpy as np
from PIL import Image, ImageDraw, ImageTk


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


def run_spaceclaim(workdir, action, source, **options):
    executable, version = find_spaceclaim()
    script = workdir / ("spaceclaim_" + action + ".py")
    result = workdir / ("result_" + action + ".json")
    report = workdir / ("spaceclaim_" + action + ".log")
    result.unlink(missing_ok=True)
    config = dict(action=action, source=str(source), result=str(result), **options)
    # ASCII 中的 Unicode 转义让老版本 SpaceClaim 也能读取中文路径。
    data = repr(json.dumps(config, ensure_ascii=True))
    script.write_text(
        "import json\nconfig = json.loads(" + data + ")\n"
        + SPACECLAIM_SCRIPT.replace("API_VERSION", version),
        encoding="ascii",
    )
    # SpaceClaim expects its path values to be quoted after the equals sign.
    args = (f'"{executable}" /Headless=True /ExitAfterScript=True /Splash=False '
            f'/RunScript="{script}" /ScriptOutput="{report}"')
    try:
        completed = subprocess.run(args, executable=str(executable), cwd=executable.parent, timeout=180,
                                   creationflags=subprocess.CREATE_NO_WINDOW)
    except subprocess.TimeoutExpired as error:
        raise RuntimeError("等待 SpaceClaim 超时。请检查 SpaceClaim 能否正常启动并取得许可证。") from error
    if not result.is_file():
        detail = report.read_text(encoding="utf-8-sig", errors="replace").strip() if report.exists() else ""
        raise RuntimeError(f"SpaceClaim 未返回结果（退出码 {completed.returncode}）。\n{detail[-2500:]}")
    payload = json.loads(result.read_text(encoding="ascii"))
    if "error" in payload:
        raise RuntimeError("SpaceClaim 处理失败。\n" + payload["error"])
    return payload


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


class App:
    def __init__(self, root, workdir):
        self.root, self.workdir = root, workdir
        self.source = None
        self.viewer = None
        self.faces = []
        self.names = []
        self.busy = False
        self.snapshot = workdir / "source.scdoc"
        root.title("SpaceClaim 边界面命名")
        root.geometry("1050x660")
        root.minsize(820, 540)
        _vu_theme(root)
        _vu_title(root, "SpaceClaim 边界面命名", "打开流体域 STEP → 选择并命名边界 → 保存 SpaceClaim", "脚本 04")
        root.protocol("WM_DELETE_WINDOW", lambda: None if self.busy else root.destroy())
        outer = ttk.Frame(root, padding=12)
        outer.pack(fill="both", expand=True)
        toolbar = ttk.Frame(outer, style="VUCard.TFrame", padding=(9,5))
        toolbar.pack(fill="x", pady=(0, 8))
        self.open_button = ttk.Button(toolbar, text="打开 STEP…", style="VUPrimary.TButton", command=self.open_step)
        self.open_button.pack(side="left")
        self.save_button = ttk.Button(toolbar, text="另存为 SpaceClaim…", command=self.save, state="disabled")
        self.save_button.pack(side="left", padx=8)
        self.status = tk.StringVar(value="请选择流体域 STEP。")
        _vu_status(root, self.status, side="bottom")
        split = ttk.Panedwindow(outer, orient="horizontal")
        split.pack(fill="both", expand=True)
        self.model_frame = ttk.LabelFrame(split, text="01  模型预览", padding=5)
        side = ttk.LabelFrame(split, text="02  选择与命名", padding=8)
        split.add(self.model_frame, weight=3)
        split.add(side, weight=1)
        ttk.Label(side, text="边界面").pack(anchor="w", pady=(0, 5))
        list_frame = ttk.Frame(side)
        list_frame.pack(fill="both", expand=True)
        self.listing = tk.Listbox(list_frame, selectmode="extended", exportselection=False, width=30)
        scrollbar = ttk.Scrollbar(list_frame, orient="vertical", command=self.listing.yview)
        self.listing.configure(yscrollcommand=scrollbar.set)
        self.listing.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")
        self.listing.bind("<<ListboxSelect>>", self.update_selection)
        form = ttk.Frame(side)
        form.pack(fill="x", pady=(8, 0))
        self.name = ttk.Entry(form, width=20)
        self.name.pack(side="left", fill="x", expand=True)
        self.name.bind("<Return>", lambda _event: self.assign(self.name.get()))
        ttk.Button(form, text="命名所选", style="VUPrimary.TButton", command=lambda: self.assign(self.name.get())).pack(side="right")
        presets = ttk.Frame(side)
        presets.pack(fill="x", pady=5)
        for name, label in [("liquid_inlet", "液体入口"), ("gas_inlet", "进气口"), ("outlet", "出口")]:
            ttk.Button(presets, text=label, command=lambda n=name: self.assign(n)).pack(side="left")
        ttk.Button(side, text="其余未命名面设为 wall", command=self.name_walls).pack(fill="x")
        view_controls = ttk.Frame(side)
        view_controls.pack(fill="x", pady=(8, 0))
        self.isolated = tk.BooleanVar(value=False)
        ttk.Checkbutton(view_controls, text="仅看所选面", variable=self.isolated,
                        command=self.update_selection).pack(side="left")
        ttk.Button(view_controls, text="重置视图",
                   command=lambda: self.viewer and self.viewer.reset()).pack(side="right")
        ttk.Label(outer, text="左键拖动旋转 · Ctrl＋左键拖动平移 · 滚轮缩放 · 点击选面 · Ctrl＋单击多选").pack(anchor="w", pady=(6, 0))

    def background(self, status, work, complete):
        self.busy = True
        self.status.set(status)
        self.open_button.configure(state="disabled")
        self.save_button.configure(state="disabled")
        queue = Queue()

        def worker():
            try:
                queue.put((True, work()))
            except Exception as error:
                queue.put((False, str(error)))

        def poll():
            try:
                success, data = queue.get_nowait()
            except Empty:
                self.root.after(100, poll)
                return
            self.busy = False
            self.open_button.configure(state="normal")
            if self.faces:
                self.save_button.configure(state="normal")
            if success:
                complete(data)
            else:
                self.status.set("操作失败，可重试。")
                messagebox.showerror("SpaceClaim", data, parent=self.root)

        Thread(target=worker, daemon=True).start()
        self.root.after(100, poll)

    def open_step(self):
        filename = filedialog.askopenfilename(
            parent=self.root, title="选择流体域 STEP 文件",
            initialdir=str(self.source.parent if self.source else Path(__file__).resolve().parent),
            filetypes=[("STEP 文件", "*.step *.stp")],
        )
        if not filename:
            return
        source = Path(filename)
        imported = self.workdir / "imported.scdoc"
        imported.unlink(missing_ok=True)

        def load():
            payload = run_spaceclaim(self.workdir, "import", source, snapshot=str(imported))
            if not imported.is_file():
                raise RuntimeError("SpaceClaim 未生成用于保存面组的临时文档。")
            imported.replace(self.snapshot)
            return payload["faces"]

        def ready(faces):
            self.source, self.faces = source, faces
            self.names = [""] * len(faces)
            self.isolated.set(False)
            if self.viewer:
                self.viewer.destroy()
            self.viewer = ModelView(self.model_frame, faces, self.pick_face)
            self.viewer.pack(fill="both", expand=True)
            self.refresh_list()
            self.save_button.configure(state="normal")

        self.background("正在通过 SpaceClaim 读取 STEP…", load, ready)

    def refresh_list(self, selection=()):
        self.listing.delete(0, "end")
        for i, name in enumerate(self.names):
            component = self.faces[i].get("component")
            suffix = f"    ·    {component}" if component else ""
            self.listing.insert("end", f"{i+1:>3}    {name or '未命名'}{suffix}")
        for i in selection:
            self.listing.selection_set(i)
        if selection:
            self.listing.see(selection[0])
        self.update_selection()
        self.status.set(f"{self.source.name} · 已命名 {sum(map(bool, self.names))}/{len(self.names)} 面")

    def pick_face(self, number, toggle):
        if not toggle:
            self.listing.selection_clear(0, "end")
        if toggle and self.listing.selection_includes(number):
            self.listing.selection_clear(number)
        else:
            self.listing.selection_set(number)
        self.listing.see(number)
        self.update_selection()

    def update_selection(self, _event=None):
        if self.viewer:
            self.viewer.selected = set(self.listing.curselection())
            self.viewer.isolated = self.isolated.get()
            self.viewer.schedule_draw()

    def assign(self, name):
        if self.busy:
            return
        selected = self.listing.curselection()
        name = name.strip()
        if not selected or not re.fullmatch(r"[a-z][a-z0-9_-]*", name):
            messagebox.showwarning("命名边界面", "请选择要命名的面，并填写英文小写组名。可用数字、下划线和连字符。",
                                   parent=self.root)
            return
        for number in selected:
            self.names[number] = name
        self.refresh_list(selected)

    def name_walls(self):
        if self.faces and not self.busy:
            if not any(self.names):
                messagebox.showinfo("命名边界面", "请先给开口命名，再将余下面归入 wall。", parent=self.root)
                return
            self.names = [name or "wall" for name in self.names]
            self.refresh_list(self.listing.curselection())

    def save(self):
        if not self.faces or self.busy:
            return
        if "" in self.names:
            messagebox.showwarning("还有面未命名", "请先给开口命名，再给其余面分组。", parent=self.root)
            return
        filename = filedialog.asksaveasfilename(
            parent=self.root, title="选择命名后文件的保存位置和文件名",
            initialdir=str(self.source.parent), initialfile=self.source.stem + "_named.scdoc",
            defaultextension=".scdoc", filetypes=[("SpaceClaim 文档", "*.scdoc")],
        )
        if not filename:
            return
        output = Path(filename)
        if output.suffix.lower() != ".scdoc":
            messagebox.showwarning("保存格式", "请选择 .scdoc 格式保存边界面组。", parent=self.root)
            return
        groups = defaultdict(list)
        for name, face in zip(self.names, self.faces):
            groups[name].append(face["id"])
        staged = self.workdir / "named.scdoc"

        def export():
            staged.unlink(missing_ok=True)
            run_spaceclaim(self.workdir, "save", self.snapshot,
                           groups=sorted(groups.items()), output=str(staged))
            if not staged.is_file() or staged.stat().st_size == 0:
                raise RuntimeError("SpaceClaim 没有生成已命名的文件。")
            with NamedTemporaryFile(dir=output.parent, prefix=".spaceclaim_", delete=False) as temp:
                replacement = Path(temp.name)
            try:
                shutil.copyfile(staged, replacement)
                replacement.replace(output)
            finally:
                replacement.unlink(missing_ok=True)
            return output

        def done(saved):
            self.status.set(f"已保存 {len(groups)} 个面组")
            messagebox.showinfo("保存完成", str(saved), parent=self.root)

        self.background("正在用 SpaceClaim 写入面组并保存…", export, done)


def main():
    root = tk.Tk()
    with TemporaryDirectory(prefix="spaceclaim_faces_") as folder:
        app = App(root, Path(folder))
        root.after(150, app.open_step)
        root.mainloop()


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




if __name__ == "__main__":
    main()

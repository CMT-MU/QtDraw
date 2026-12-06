# SPDX-License-Identifier: MPL-2.0
# Copyright (C) 2021- The QtDraw developers
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Core widget to draw 3d objects via PyVista.

This module provides a class to draw various
3d objects, and manage data, view, and so on.
"""

import os
import re
import ast
import inspect
import logging
import threading
from collections import OrderedDict
from pathlib import Path
import subprocess
import shutil
import tempfile
import numpy as np
import copy
from functools import lru_cache, wraps
from contextlib import contextmanager
from PySide6.QtWidgets import QMainWindow, QMenu, QSizePolicy
from PySide6.QtGui import QCursor, QMouseEvent
from PySide6.QtCore import QEvent, Qt, QCoreApplication, Signal, QSize, QObject, QModelIndex
import pyvista as pv
from pyvistaqt import QtInteractor

from qtdraw.core.pyvista_widget_setting import (
    default_status,
    default_preference,
    object_default,
    COLUMN_NAME_CHECK,
    COLUMN_NAME_ACTOR,
    COLUMN_LABEL,
    COLUMN_LABEL_CHECK,
    COLUMN_LABEL_ACTOR,
    COLUMN_CELL,
    COLUMN_POSITION,
    COLUMN_ISOSURFACE_FILE,
    CHOP,
)
from qtdraw.core.pyvista_widget_setting import widget_detail as detail
from qtdraw.widget.validator import check_cell
from qtdraw.core.qtdraw_info import __version__, __date__, __author__
from qtdraw.widget.mathjax import MathJaxSVG
from qtdraw.widget.group_model import GroupModel
from qtdraw.widget.tab_group_view import TabGroupView
from qtdraw.widget.qt_event_util import get_qt_application
from qtdraw.widget.logging_util import LogWidget
from qtdraw.widget.color_palette import all_colors, custom_colormap, check_color
from qtdraw.parser.read_material import parse_draw, draw
from qtdraw.parser.xsf import extract_data_xsf
from qtdraw.parser.converter import convert_version3
from qtdraw.util.util import text_to_list, apply, read_dict, str_to_sympy, check_multipie, multipie_message, to_plain
from qtdraw.util.util_axis import (
    create_axes_widget,
    create_unit_cell,
    create_cell_grid,
    get_lattice_vector,
    get_repeat_range,
    get_outside_box,
    get_camera_params,
    # get_hkl_from_camera,
)
from qtdraw.util.basic_object import (
    create_sphere,
    create_bond,
    create_vector,
    create_orbital,
    create_stream,
    create_line,
    create_plane,
    create_circle,
    create_torus,
    create_ellipsoid,
    create_toroid,
    create_box,
    create_polygon,
    create_text3d,
    create_text2d,
    create_spline,
    create_spline_t,
    create_isosurface,
    create_orbital_data,
    create_stream_data,
    arrow_length,
)

# add_mesh takes remove_existing_actor (not in pyvista 0.46).
REMOVE_EXISTING_ACTOR = "remove_existing_actor" in inspect.signature(pv.plotting.plotter.BasePlotter.add_mesh).parameters


# ==================================================
def convert_to_str(v):
    """
    Convert from object to str, and remove spaces.

    Args:
        v (Any): object.

    Returns:
        - (str) -- converted str.
    """
    return str(v).replace(" ", "").replace("\t", "").replace("\n", "")


# ==================================================
def get_data_range(data):
    v1 = data.min()
    v2 = data.max()
    v = max(abs(v1), abs(v2))
    if v1 * v2 < 0.0:
        clim = [-v, v]
    elif v1 < 0.0:
        clim = [-v, 0.0]
    else:
        clim = [0.0, v]
    return clim


# ==================================================
_PLAIN_NUMBERS = re.compile(r"[\s\[\],0-9.eE+-]*")  # numbers in (nested) lists only.
_PLAIN_INTEGERS = re.compile(r"[\s\[\],0-9+-]*")  # integers in (nested) lists only.
_MAX_CACHED = 256  # longer strings (e.g. points of a polygon) are not cached.
_MAX_CACHED_SIZE = 300  # nor larger results.
_MAX_ENTRIES = 4096
_cache = OrderedDict()  # (string, as_int) -> read-only array, least recently used first.
_cache_lock = threading.Lock()  # objects are also plotted from a thread.


# ==================================================
def _literal_list(s, pattern):
    """
    A list of plain numbers read without sympy, None if it is not one.

    :meta private:
    """
    if not pattern.fullmatch(s):
        return None
    try:
        value = ast.literal_eval(s)
    except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):  # left to sympy.
        return None
    return value if isinstance(value, (list, tuple)) else None  # a single number is left to sympy (an error).


# ==================================================
def _parse_float(s):
    """
    Parse a string of a list of numbers or expressions to floats (plain numbers without sympy, which is slow).

    :meta private:
    """
    value = _literal_list(s, _PLAIN_NUMBERS)
    if value is not None:
        try:
            return np.array(value, dtype=float)
        except (OverflowError, ValueError):  # e.g. a huge integer or a ragged list, left to sympy.
            pass
    return str_to_sympy(s, rational=False).astype(float)


# ==================================================
def _parse_int(s):
    """
    Parse a string of a list of integers or expressions to integers (truncated exactly, as sympy does).

    :meta private:
    """
    value = _literal_list(s, _PLAIN_INTEGERS)
    if value is not None:
        try:
            return np.array(value, dtype=int)
        except (OverflowError, ValueError):  # e.g. beyond int64 or a ragged list, left to sympy.
            pass
    return str_to_sympy(s).astype(int)


# ==================================================
def _parse_cached_clear():
    """
    Clear the cache of parsed strings.

    :meta private:
    """
    with _cache_lock:
        _cache.clear()


# ==================================================
def _parse_cache_size():
    """
    Number of cached strings.

    :meta private:
    """
    with _cache_lock:
        return len(_cache)


# ==================================================
def _parse_vector(s, as_int=False):
    """
    Parse a string of a list of numbers or expressions to a new array.

    Args:
        s (str): string, e.g. "[0.1,0.2,0.3]" or "[1/2,0,0]".
        as_int (bool, optional): integers (e.g. a cell) ?

    Returns:
        - (numpy.ndarray) -- new array of floats or integers.

    :meta private:
    """
    key = (s, as_int)
    with _cache_lock:
        value = _cache.get(key)
        if value is not None:
            _cache.move_to_end(key)
            return value.copy()
    value = _parse_int(s) if as_int else _parse_float(s)
    if len(s) <= _MAX_CACHED and value.size <= _MAX_CACHED_SIZE:
        with _cache_lock:
            _cache[key] = value.copy()
            if len(_cache) > _MAX_ENTRIES:
                _cache.popitem(last=False)
    return value


# ==================================================
def convert_str_vector(vector, cell="[0,0,0]", transform=True, A=None):
    """
    Convert 3-component vector(s) to A.(position+cell).

    Args:
        vector (str): vector, str([float]) or str([[float]]).
        cell (str, optional): cell, str([int]).
        transform (bool, optional): transform by using A ?
        A (numpy.ndarray, optional): A.

    Returns:
        - (numpy.ndarray) -- transformed position.
    """
    cell = _parse_vector(cell, as_int=True)
    vector = _parse_vector(vector)

    vectorT = vector + cell
    if transform:
        A = A[0:3, 0:3].T
        vectorT = vectorT @ A

    return vectorT


# ==================================================
def _caption_labels(caption, position):
    """
    Labels of a caption, one for each position.

    Args:
        caption (str): caption list, e.g. "[A,B,C]".
        position (numpy.ndarray): position(s), [float] or [[float]].

    Returns:
        - (list) -- labels, None if their number does not match the positions.

    :meta private:
    """
    labels = text_to_list(caption)
    n = 1 if np.ndim(position) == 1 else len(position)
    if not isinstance(labels, list) or len(labels) != n:
        return None
    return labels


# ==================================================
def split_filename(filename, base=None):
    """
    Split file name.

    Args:
        filename (str): filename.
        base (Path, optional): directory a relative filename is relative to, default is the current directory.

    Returns:
        - (str) -- filename with absolute path.
        - (str) -- filename with path relative to base.
        - (str) -- base filename.
        - (str) -- extension.
        - (str) -- directory.
    """
    base = Path.cwd() if base is None else Path(base)
    path = Path(filename)
    path_abs = path if path.is_absolute() else (base / path).resolve()
    path_rel = relative_path(path_abs, base)
    base = str(path_rel.stem)
    ext = str(path_rel.suffix)
    folder = str(path_abs.parent)

    return str(path_abs), str(path_rel), base, ext, folder


# ==================================================
def relative_path(path, start):
    """
    Relative path, also to a directory outside start.

    Args:
        path (Path): absolute path.
        start (Path): absolute path of a directory.

    Returns:
        - (Path) -- relative path, or absolute path if there is no relative path (e.g. another drive).
    """
    try:
        return Path(os.path.relpath(path, start))
    except ValueError:
        return Path(path)


# ==================================================
def cat_filename(base, ext=None):
    """
    Cat filename.

    Args:
        base (str): (base) filename.
        ext (str, optional): extension.

    Returns:
        - (str) -- full file name.
    """
    if ext is not None:
        base = base + ext
    path = str(Path.cwd() / Path(base))

    return path


# ==================================================
def format_text(text):
    """
    Format Python text by black command if available.

    Args:
        text (str): text to format.

    Returns:
        - (str) -- formatted text (original text if black is not available).
    """
    cmd = shutil.which("black")
    if cmd is None:
        return text
    try:
        ret = subprocess.run([cmd, "-q", "--line-length=300", "-"], input=text, capture_output=True, text=True, check=True)
    except (OSError, subprocess.SubprocessError):
        return text

    return ret.stdout


# ==================================================
def write_text_atomic(filename, text):
    """
    Write text to file atomically (the old file is kept if writing fails).

    Args:
        filename (str): file name.
        text (str): text to write.
    """
    file = Path(filename)
    fd, tmp = tempfile.mkstemp(dir=file.parent, prefix="." + file.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, mode="w", encoding="utf-8") as f:
            f.write(text)
        # keep permission of existing file, or use default one (mkstemp creates it as 0600).
        if file.exists():
            mode = file.stat().st_mode & 0o777
        else:
            umask = os.umask(0)
            os.umask(umask)
            mode = 0o666 & ~umask
        os.chmod(tmp, mode)
        os.replace(tmp, file)
    except BaseException:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise


# ==================================================
class Window(QMainWindow):
    # ==================================================
    def __init__(self, level):
        """
        Window with logging.

        Args:
            level (Level): log level.

        :meta private:
        """
        self.app = get_qt_application()
        # warnings and errors are always recorded (#291); a lower level, e.g. debug, is recorded when asked for.
        self.logger = LogWidget(level=min(level, logging.WARNING))
        super().__init__()


# ==================================================
@lru_cache(maxsize=32)
def _site_sphere(radius):
    """
    Sphere for site, shared by sites of the same size.

    Args:
        radius (float): radius.

    Returns:
        - (vtk.PolyData) -- sphere object, do not modify it.

    :meta private:
    """
    return create_sphere(radius=radius)


# ==================================================
@contextmanager
def _suppress_stderr():
    """
    Suppress output to stderr (file descriptor 2) of VTK and Qt, and restore it afterwards.

    :meta private:
    """
    try:
        saved = os.dup(2)
        inheritable = os.get_inheritable(2)
    except OSError:  # no stderr.
        yield
        return
    try:
        dev = os.open(os.devnull, os.O_WRONLY)
        try:
            os.dup2(dev, 2)
        finally:
            os.close(dev)
        yield
    finally:
        os.dup2(saved, 2, inheritable=inheritable)
        os.close(saved)


# ==================================================
def _batched(method):
    """
    Decorator: run a method in a batch, rendering once at its end (see PyVistaWidget._batch_render).

    :meta private:
    """

    @wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._batch_render():
            return method(self, *args, **kwargs)

    return wrapper


# ==================================================
def isosurface_rename(names, in_memory, old_dir, new_dir):
    """
    New names of isosurface data files, relative to a new directory.

    Args:
        names (set): data names used by rows, relative to old_dir.
        in_memory (set): names of data given without a file (kept).
        old_dir (Path): directory the names are relative to (resolved).
        new_dir (Path): new directory (resolved).

    Returns:
        - (dict) -- {name: new name} for names that change.
    """
    rename = {}
    for name in names:
        source = old_dir / name
        if name not in in_memory and source.exists():
            new_name = relative_path(source.resolve(), new_dir).as_posix()
            if new_name != name:
                rename[name] = new_name
    # a name that stays in use for other data is not available: refer to the file by its absolute path.
    kept = names - rename.keys()
    for name, new_name in rename.items():
        if new_name in kept:
            rename[name] = (old_dir / name).resolve().as_posix()
    return rename


# ==================================================
DOCUMENT_STATUS = ["origin", "cell", "crystal", "clip", "repeat", "lower", "upper"]  # status saved and undone.


# ==================================================
def same_snapshot(a, b):
    """
    Are two document snapshots the same ?

    Args:
        a (dict): snapshot, see PyVistaWidget.document_snapshot().
        b (dict): snapshot.

    Returns:
        - (bool) -- same rows, status and MultiPie status, and the same grid objects.
    """
    if a is None or b is None:
        return a is b
    if a["doc"] != b["doc"] or a["grids"].keys() != b["grids"].keys() or a["in_memory"] != b["in_memory"]:
        return False
    return all(a["grids"][k] is b["grids"][k] for k in a["grids"])


# ==================================================
def _delete_temporary_widget(widget):
    """
    Close a temporary off-screen widget and delete it.

    Args:
        widget (PyVistaWidget): temporary widget.

    Note:
        - closing schedules its deletion (see closeEvent). It is deleted here at once, as a script may have no
          event loop afterwards, and also if closing fails. Its render window is already finalized by close().

    :meta private:
    """
    try:
        widget.close()
    finally:
        widget.deleteLater()
        QCoreApplication.sendPostedEvents(widget, QEvent.DeferredDelete)


# ==================================================
def create_qtdraw_file(filename, callback, formatted=True):
    """
    Create QtDraw file as background.

    Args:
        filename (str): full filename.
        callback (function): callback to draw objects, f(widget).
        formatted (bool, optional): format the file by black (if available) ?

    Note:
        - the callback may also save other files with widget.save(): drawing many files in one widget is much faster
          than calling this function for each file (creating and closing a widget takes a few seconds).
    """
    filename = Path(filename).absolute()  # before the callback, which may change the current directory.
    app = get_qt_application()
    widget = PyVistaWidget(off_screen=True)
    try:
        callback(widget)
        widget.save(str(filename), formatted)
    finally:
        _delete_temporary_widget(widget)
    app.quit()


# ==================================================
def convert_qtdraw_v3(filename):
    """
    Convert qtdraw file to version 3.

    Args:
        filename (str): filename.
    """
    src = Path(filename).absolute().resolve()  # a symbolic link is followed, as load() does.
    app = get_qt_application()
    widget = PyVistaWidget(off_screen=True)
    try:
        widget.load(str(src))
        widget.save(str(src.with_name(src.stem + "_v3" + src.suffix)))  # next to the source.
    finally:
        _delete_temporary_widget(widget)
    app.quit()


# ==================================================
class PlotSignal(QObject):
    """
    Plot signal.

    :meta private:
    """

    # signal for plotting an object.
    plot = Signal(QModelIndex, dict, np.ndarray)  # index, data, pointT.

    def __init__(self, instance, f):
        """
        For dict type of signal.

        Args:
            instance (Any): PyVistaWidget instance.
            f (function): function object.
        """
        super().__init__()
        self.plot.connect(lambda index, data, positionT: f(instance, index, data, positionT))


# ==================================================
class PyVistaWidget(QtInteractor):
    # signal for write info.
    # message.
    message = Signal(str)  #: :meta private:
    # none.
    data_removed = Signal()  #: :meta private:
    document_changed = Signal()  #: :meta private:
    status_changed = Signal()  #: :meta private:
    # view index.
    camera_view = Signal(list)  #: :meta private:

    # ==================================================
    def __init__(self, parent=None, off_screen=False):
        """
        Widget for 3d plot layer using PyVista.

        Args:
            parent (QWidget, optional): parent.
            off_screen (bool, optional): off screen ?
        """
        os.environ["PYVISTA_QT_BACKEND"] = "PySide6"
        # avoid recursion of the close() until the PyVistaWidget.__init__() is called, see pyvistaqt/plotting.py.
        self._closed = True
        self._close_done = False  # closeEvent can be called again when the widget is deleted.

        # set default.
        self._off_screen = off_screen
        self._document_dir = None  # directory of the drawing file, data file names are relative to it.
        self._batch_depth = 0  # nesting depth of _batch_render().
        self._batch_dirty = False  # render requested during the current batch ?
        self.clear_info()

        # set interactor (suppress messages of VTK and Qt during initialization only).
        with _suppress_stderr():
            super().__init__(
                parent=parent,
                off_screen=self._off_screen,
                multi_samples=detail["multi_samples"],
                line_smoothing=detail["line_smoothing"],
                point_smoothing=detail["point_smoothing"],
                polygon_smoothing=detail["polygon_smoothing"],
                auto_update=detail["auto_update"],
            )
        assert not self._closed

        if off_screen:
            if self.ren_win:
                self.ren_win.SetOffScreenRendering(1)  # rendering window off.

        # set mathjax converter.
        self._mathjax = MathJaxSVG()

        # set data model.
        self.init_data_model()

        if detail["anti_aliasing"]:
            self.enable_anti_aliasing()
        else:
            self.disable_anti_aliasing()

        # set minimum window size.
        self.setMinimumSize(QSize(*detail["minimum_window_size"]))
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)

        # set picking actor.
        if not self._off_screen:
            self.enable_mesh_picking(
                self.show_context_menu,
                use_actor=True,
                show=False,
                show_message=False,
            )

        # create data view group.
        self._tab_group_view = TabGroupView(self, self._data, mathjax=self._mathjax)
        self._tab_group_view.resize(800, 600)

        # add "e" key to open data view group.
        if not self._off_screen:
            self.add_key_event(detail["data_edit_key"], self.open_tab_group_view)

        # connection.
        for object_type, model in self._data.items():
            model.dataModified.connect(self.plot_data)
            model.dataRemoved.connect(self.remove_data)
            model.checkChanged.connect(self.change_check_state)
            self._tab_group_view.view[object_type].selectionChanged.connect(self.change_selection)

        # create signal and connection for objects (row, data).
        self._plot_signal = {}
        for object_type in object_default.keys():
            f = getattr(PyVistaWidget, "plot_data_" + object_type)
            self._plot_signal[object_type] = PlotSignal(self, f)

        self._mp_data = None
        self._loading = False  # True while data_removed is emitted after loading a file.
        self.replaced_cells = []  # invalid cells of the last loaded file, set to the defaults (see load).

        # refresh.
        self.refresh()
        self.set_view()

    # ==================================================
    def render(self):
        """
        Render, or only note the request while a batch of changes is made (see _batch_render).

        :meta private:
        """
        if self._batch_depth > 0:
            self._batch_dirty = True
            return None
        return super().render()

    # ==================================================
    @contextmanager
    def _batch_render(self, log_render_error=False):
        """
        Make a batch of changes, rendering once at its end instead of once for each object.

        Args:
            log_render_error (bool, optional): only log a failing render also after a successful batch ?

        Note:
            - at most one render is submitted when the outermost batch ends (none if nothing requested it).
            - if the batch fails, its exception is kept, and a failing render is only logged.
            - batches are used in the GUI thread only, without processing events inside them.

        :meta private:
        """
        self._batch_depth += 1
        failed = True
        try:
            yield
            failed = False
        finally:
            self._batch_depth -= 1
            if self._batch_depth == 0 and self._batch_dirty:
                self._batch_dirty = False
                if not self._closed:
                    if failed or log_render_error:
                        try:
                            self.render()
                        except Exception as e:  # keep original exception.
                            self.write_info(f"* failed to render: {e}")
                    else:
                        self.render()

    # ==================================================
    @property
    def actors(self):
        """
        Access to renderer.actors.

        :meta private:
        """
        # in order to access directly to renderer.actors.
        try:
            return self.renderer.actors
        except AttributeError:
            return {}

    # ==================================================
    def clear_info(self):
        """
        Clear info.

        :meta private:
        """
        self.set_theme()
        self._status = copy.deepcopy(default_status)
        self._status["multipie"] = {}  # for multipie.
        self._status["plus"] = {}  #  for temporaly working purpose.
        self.set_additional_status()
        self._preference = copy.deepcopy(default_preference)
        self._label_counter = 0  # id for label actor.
        self._object_counter = 0  # id for object actor.
        self._isosurface_data = {}
        self._isosurface_in_memory = set()  # names of data given without a file.
        self._backup = None
        self._block_remove_isosurface = False
        self._block_remove_actor = False  # actors are removed at once (clear).

    # ==================================================
    def set_additional_status(self):
        """
        Set additional status.

        :meta private:
        """
        cell, A = get_lattice_vector(self._status["crystal"], self._status["cell"])
        i1, dims = get_repeat_range(self._status["lower"], self._status["upper"])
        self._status["cell"] = cell  # update.
        self._status["plus"]["A"] = A  # addition.
        self._status["plus"]["ilower"] = i1  # addition.
        self._status["plus"]["dims"] = dims  # addition.

    # ==================================================
    # add_object_type
    # ==================================================
    def add_site(
        self,
        size=None,
        color=None,
        opacity=None,
        position=None,
        cell=None,
        name=None,
        label=None,
        margin=None,
        show=None,
        show_label=None,
    ):
        """
        Add site.

        Args:
            size (float, optional): site size. (default: 0.1)
            color (str, optional): site color. (default: darkseagreen)
            opacity (float, optional): opacity, [0,1]. (default: 1.0)
            position (str, optional): position in cell, [x,y,z]. (default: [0,0,0])
            cell (str, optional): cell, [nx,ny,nz]. (default: [0,0,0])
            name (str, optional): name of group. (default: untitled)
            label (str, optional): label. (default: label)
            margin (int, optional): label margin. (default: 3)
            show (bool, optional): show the object ? (default: True)
            show_label (bool, optional): show the label ? (default: preference label.default_check if label is given, else False)

        Note:
            - if keyword is None, default value is used.
        """
        row_data = self.set_common_row_data("site", opacity, position, cell, name, label, margin, show, show_label)

        if size is not None:
            row_data["size"] = convert_to_str(size)
        if color is not None:
            row_data["color"] = convert_to_str(color)

        row_data = list(row_data.values())
        self._data["site"].append_row(row_data)

    # ==================================================
    def add_bond(
        self,
        direction=None,
        width=None,
        color=None,
        color2=None,
        cartesian=None,
        opacity=None,
        position=None,
        cell=None,
        name=None,
        label=None,
        margin=None,
        show=None,
        show_label=None,
    ):
        """
        Add bond.

        Args:
            direction (str, optional): bond direction. (default: [0,0,1])
            width (float, optional): bond width. (default: 0.02)
            color (str, optional): bond color (tail side). (default: silver)
            color2 (str, optional): bond color (head side). (default: silver)
            cartesian (bool, optional): cartesian coordinate for direction ? (default: False)
            opacity (float, optional): opacity, [0,1]. (default: 1.0)
            position (str, optional): position in cell, [x,y,z]. (default: [0,0,0])
            cell (str, optional): cell, [nx,ny,nz]. (default: [0,0,0])
            name (str, optional): name of group. (default: untitled)
            label (str, optional): label. (default: label)
            margin (int, optional): label margin. (default: 3)
            show (bool, optional): show the object ? (default: True)
            show_label (bool, optional): show the label ? (default: preference label.default_check if label is given, else False)

        Note:
            - if keyword is None, default value is used.
            - bond position is at center.
        """
        row_data = self.set_common_row_data("bond", opacity, position, cell, name, label, margin, show, show_label)

        if direction is not None:
            if isinstance(direction, np.ndarray):
                direction = direction.tolist()
            row_data["direction"] = convert_to_str(direction)
        if width is not None:
            row_data["width"] = convert_to_str(width)
        if color is not None:
            row_data["color"] = convert_to_str(color)
        if color2 is not None:
            row_data["color2"] = convert_to_str(color2)
        if cartesian is not None:
            row_data["cartesian_check"] = cartesian

        row_data = list(row_data.values())
        self._data["bond"].append_row(row_data)

    # ==================================================
    def add_vector(
        self,
        direction=None,
        length=None,
        width=None,
        offset=None,
        color=None,
        cartesian=None,
        shaft_R=None,
        tip_R=None,
        tip_length=None,
        opacity=None,
        position=None,
        cell=None,
        name=None,
        label=None,
        margin=None,
        show=None,
        show_label=None,
    ):
        """
        Add vector.

        Args:
            direction (str, optional): vector direction. (default: [0,0,1])
            length (float, optional): vector length. (default: 1.0)
            width (float, optional): vector width. (default: 0.02)
            offset (float, optional): vector offset. (default: -0.43)
            color (str, optional): vector color. (default: orange)
            cartesian (bool, optional): cartesian coordinate for direction ? (default: True)
            shaft_R (float, optional): shaft radius. (default: 1.0)
            tip_R (float, optional): tip radius. (default: 2.0)
            tip_length (float, optional): tip length. (default: 0.25)
            opacity (float, optional): opacity, [0,1]. (default: 1.0)
            position (str, optional): position in cell, [x,y,z]. (default: [0,0,0])
            cell (str, optional): cell, [nx,ny,nz]. (default: [0,0,0])
            name (str, optional): name of group. (default: untitled)
            label (str, optional): label. (default: label)
            margin (int, optional): label margin. (default: 3)
            show (bool, optional): show the object ? (default: True)
            show_label (bool, optional): show the label ? (default: preference label.default_check if label is given, else False)

        Note:
            - if keyword is None, default value is used.
            - if length is negative, norm of direction multiplied by ``|length|`` is used.
        """
        row_data = self.set_common_row_data("vector", opacity, position, cell, name, label, margin, show, show_label)

        if direction is not None:
            if isinstance(direction, np.ndarray):
                direction = direction.tolist()
            row_data["direction"] = convert_to_str(direction)
        if length is not None:
            row_data["length"] = convert_to_str(length)
        if width is not None:
            row_data["width"] = convert_to_str(width)
        if offset is not None:
            row_data["offset"] = convert_to_str(offset)
        if color is not None:
            row_data["color"] = convert_to_str(color)
        if cartesian is not None:
            row_data["cartesian_check"] = cartesian
        if shaft_R is not None:
            row_data["shaft R"] = convert_to_str(shaft_R)
        if tip_R is not None:
            row_data["tip R"] = convert_to_str(tip_R)
        if tip_length is not None:
            row_data["tip length"] = convert_to_str(tip_length)

        row_data = list(row_data.values())
        self._data["vector"].append_row(row_data)

    # ==================================================
    def add_orbital(
        self,
        shape=None,
        surface=None,
        size=None,
        range=None,
        color=None,
        opacity=None,
        position=None,
        cell=None,
        name=None,
        label=None,
        margin=None,
        show=None,
        show_label=None,
    ):
        """
        Add orbital.

        Args:
            shape (str, optional): orbital shape polynomial in terms of (x,y,z,r). (default: 3z**2-r**2)
            surface (str, optional): orbital colormap polynomial in terms of (x,y,z,r). (default: "")
            size (float, optional): orbital size. (default: 0.5)
            range (list, optional): plot range of [th,phi]. (default: [[0,180],[0,360]])
            color (str, optional): orbital color or colormap. (default: Wistia)
            opacity (float, optional): opacity, [0,1]. (default: 1.0)
            position (str, optional): position in cell, [x,y,z]. (default: [0,0,0])
            cell (str, optional): cell, [nx,ny,nz]. (default: [0,0,0])
            name (str, optional): name of group. (default: untitled)
            label (str, optional): label. (default: label)
            margin (int, optional): label margin. (default: 3)
            show (bool, optional): show the object ? (default: True)
            show_label (bool, optional): show the label ? (default: preference label.default_check if label is given, else False)

        Note:
            - if keyword is None, default value is used.
            - if surface is "", the same one of shape is used.
            - if size is positive, max. value is equivalent to size.
            - if size is negative, abs. value is scaled by size.
        """
        row_data = self.set_common_row_data("orbital", opacity, position, cell, name, label, margin, show, show_label)

        if shape is not None:
            row_data["shape"] = shape
        if surface is None or surface == "":
            row_data["surface"] = row_data["shape"]
        else:
            row_data["surface"] = surface
        if size is not None:
            row_data["size"] = convert_to_str(size)
        if range is not None:
            if isinstance(range, np.ndarray):
                range = range.tolist()
            row_data["range"] = convert_to_str(range)
        if color is not None:
            row_data["color"] = convert_to_str(color)

        row_data = list(row_data.values())
        self._data["orbital"].append_row(row_data)

    # ==================================================
    def add_stream(
        self,
        shape=None,
        vector=None,
        size=None,
        range=None,
        division=None,
        length=None,
        width=None,
        offset=None,
        abs_scale=None,
        color=None,
        component=None,
        shaft_R=None,
        tip_R=None,
        tip_length=None,
        opacity=None,
        position=None,
        cell=None,
        name=None,
        label=None,
        margin=None,
        show=None,
        show_label=None,
    ):
        """
        Add stream.

        Args:
            shape (str, optional): shape polynomial on which stream put. (default: 1)
            vector (str, optional): stream polynomials for [x,y,z] components. (default: [x,y,z])
            size (float, optional): shape size. (default: 0.5)
            range (list, optional): plot range of [th,phi]. (default: [[0,180],[0,360]])
            division (list, optional): division of stream of [th,phi]. (default: [9,18])
            length (float, optional): stream arrow size. (default: 0.1)
            width (float, optional): stream arrow width. (default: 0.01)
            offset (float, optional): stream arrow offset. (default: -0.43)
            abs_scale (bool, optional): stream arrow scaled ? (default: False)
            color (str, optional): stream arrow color or colormap. (default: coolwarm)
            component (str, optional): use component or abs, "x/y/z/abs". (default: abs)
            shaft_R (float, optional): shaft radius. (default: 1.0)
            tip_R (float, optional): tip radius. (default: 2.0)
            tip_length (float, optional): tip length. (default: 0.25)
            opacity (float, optional): opacity, [0,1]. (default: 1.0)
            position (str, optional): position in cell, [x,y,z]. (default: [0,0,0])
            cell (str, optional): cell, [nx,ny,nz]. (default: [0,0,0])
            name (str, optional): name of group. (default: untitled)
            label (str, optional): label. (default: label)
            margin (int, optional): label margin. (default: 3)
            show (bool, optional): show the object ? (default: True)
            show_label (bool, optional): show the label ? (default: preference label.default_check if label is given, else False)

        Note:
            - if keyword is None, default value is used.
            - if size is negative, shape is normalized.
        """
        row_data = self.set_common_row_data("stream", opacity, position, cell, name, label, margin, show, show_label)

        if shape is not None:
            row_data["shape"] = shape
        if vector is not None:
            row_data["vector"] = vector
        if size is not None:
            row_data["size"] = convert_to_str(size)
        if range is not None:
            if isinstance(range, np.ndarray):
                range = range.tolist()
            row_data["range"] = convert_to_str(range)
        if division is not None:
            if isinstance(division, np.ndarray):
                division = division.tolist()
            row_data["division"] = convert_to_str(division)
        if length is not None:
            row_data["length"] = convert_to_str(length)
        if width is not None:
            row_data["width"] = convert_to_str(width)
        if offset is not None:
            row_data["offset"] = convert_to_str(offset)
        if abs_scale is not None:
            row_data["abs_scale_check"] = abs_scale
        if color is not None:
            row_data["color"] = convert_to_str(color)
        if component is not None:
            row_data["component"] = convert_to_str(component)
        if shaft_R is not None:
            row_data["shaft R"] = convert_to_str(shaft_R)
        if tip_R is not None:
            row_data["tip R"] = convert_to_str(tip_R)
        if tip_length is not None:
            row_data["tip length"] = convert_to_str(tip_length)

        row_data = list(row_data.values())
        self._data["stream"].append_row(row_data)

    # ==================================================
    def add_line(
        self,
        direction=None,
        width=None,
        arrow1=None,
        arrow2=None,
        tip_R=None,
        tip_length=None,
        color=None,
        cartesian=None,
        opacity=None,
        position=None,
        cell=None,
        name=None,
        label=None,
        margin=None,
        show=None,
        show_label=None,
    ):
        """
        Add line.

        Args:
            direction (str, optional): line direction. (default: [0,0,1])
            width (float, optional): line width. (default: 0.02)
            arrow1 (bool, optional): arrow (tail side) ? (default: False)
            arrow2 (bool, optional): arrow (head side) ? (default: False)
            tip_R (float, optional): arrow tip radius. (default: 2.0)
            tip_length (float, optional): arrow tip length. (default: 0.1)
            color (str, optional): line color. (default: strawberry)
            cartesian (bool, optional): cartesian coordinate for direction ? (default: False)
            opacity (float, optional): opacity, [0,1]. (default: 1.0)
            position (str, optional): position in cell, [x,y,z]. (default: [0,0,0])
            cell (str, optional): cell, [nx,ny,nz]. (default: [0,0,0])
            name (str, optional): name of group. (default: untitled)
            label (str, optional): label. (default: label)
            margin (int, optional): label margin. (default: 3)
            show (bool, optional): show the object ? (default: True)
            show_label (bool, optional): show the label ? (default: preference label.default_check if label is given, else False)

        Note:
            - if keyword is None, default value is used.
        """
        row_data = self.set_common_row_data("line", opacity, position, cell, name, label, margin, show, show_label)

        if direction is not None:
            if isinstance(direction, np.ndarray):
                direction = direction.tolist()
            row_data["direction"] = convert_to_str(direction)
        if width is not None:
            row_data["width"] = convert_to_str(width)
        if arrow1 is not None:
            row_data["arrow1_check"] = arrow1
        if arrow2 is not None:
            row_data["arrow2_check"] = arrow2
        if tip_R is not None:
            row_data["tip R"] = convert_to_str(tip_R)
        if tip_length is not None:
            row_data["tip length"] = convert_to_str(tip_length)
        if color is not None:
            row_data["color"] = convert_to_str(color)
        if cartesian is not None:
            row_data["cartesian_check"] = cartesian

        row_data = list(row_data.values())
        self._data["line"].append_row(row_data)

    # ==================================================
    def add_plane(
        self,
        normal=None,
        x_size=None,
        y_size=None,
        color=None,
        width=None,
        grid=None,
        grid_color=None,
        cartesian=None,
        opacity=None,
        position=None,
        cell=None,
        name=None,
        label=None,
        margin=None,
        show=None,
        show_label=None,
    ):
        """
        Add plane.

        Args:
            normal (str, optional): plane normal vector. (default: [0,0,1])
            x_size (float, optional): plane x size. (default: 1.0)
            y_size (float, optional): plane y size. (default: 1.0)
            color (str, optional): plane color. (default: sky)
            width (float, optional): plane grid width. (default: 2.0)
            grid (bool, optional): grid ? (default: False)
            grid_color (str, optional): grid color. (default: black)
            cartesian (bool, optional): cartesian coordinate for normal ? (default: True)
            opacity (float, optional): opacity, [0,1]. (default: 1.0)
            position (str, optional): position in cell, [x,y,z]. (default: [0,0,0])
            cell (str, optional): cell, [nx,ny,nz]. (default: [0,0,0])
            name (str, optional): name of group. (default: untitled)
            label (str, optional): label. (default: label)
            margin (int, optional): label margin. (default: 3)
            show (bool, optional): show the object ? (default: True)
            show_label (bool, optional): show the label ? (default: preference label.default_check if label is given, else False)

        Note:
            - if keyword is None, default value is used.
        """
        row_data = self.set_common_row_data("plane", opacity, position, cell, name, label, margin, show, show_label)

        if normal is not None:
            if isinstance(normal, np.ndarray):
                normal = normal.tolist()
            row_data["normal"] = convert_to_str(normal)
        if x_size is not None:
            row_data["x_size"] = convert_to_str(x_size)
        if y_size is not None:
            row_data["y_size"] = convert_to_str(y_size)
        if color is not None:
            row_data["color"] = convert_to_str(color)
        if width is not None:
            row_data["width"] = convert_to_str(width)
        if grid is not None:
            row_data["grid_check"] = grid
        if grid_color is not None:
            row_data["grid_color"] = convert_to_str(grid_color)
        if cartesian is not None:
            row_data["cartesian_check"] = cartesian

        row_data = list(row_data.values())
        self._data["plane"].append_row(row_data)

    # ==================================================
    def add_circle(
        self,
        normal=None,
        size=None,
        color=None,
        width=None,
        edge=None,
        edge_color=None,
        cartesian=None,
        opacity=None,
        position=None,
        cell=None,
        name=None,
        label=None,
        margin=None,
        show=None,
        show_label=None,
    ):
        """
        Add circle.

        Args:
            normal (str, optional): circle normal vector. (default: [0,0,1])
            size (float, optional): circle size. (default: 0.5)
            color (str, optional): circle color. (default: salmon)
            width (float, optional): edge width. (default: 2.0)
            edge (bool, optional): edge ? (default: True)
            edge_color (str, optional): edge color. (default: black)
            cartesian (bool, optional): cartesian coordinate for normal ? (default: True)
            opacity (float, optional): opacity, [0,1]. (default: 1.0)
            position (str, optional): position in cell, [x,y,z]. (default: [0,0,0])
            cell (str, optional): cell, [nx,ny,nz]. (default: [0,0,0])
            name (str, optional): name of group. (default: untitled)
            label (str, optional): label. (default: label)
            margin (int, optional): label margin. (default: 3)
            show (bool, optional): show the object ? (default: True)
            show_label (bool, optional): show the label ? (default: preference label.default_check if label is given, else False)

        Note:
            - if keyword is None, default value is used.
        """
        row_data = self.set_common_row_data("circle", opacity, position, cell, name, label, margin, show, show_label)

        if normal is not None:
            if isinstance(normal, np.ndarray):
                normal = normal.tolist()
            row_data["normal"] = convert_to_str(normal)
        if size is not None:
            row_data["size"] = convert_to_str(size)
        if color is not None:
            row_data["color"] = convert_to_str(color)
        if width is not None:
            row_data["width"] = convert_to_str(width)
        if edge is not None:
            row_data["edge_check"] = edge
        if edge_color is not None:
            row_data["edge_color"] = convert_to_str(edge_color)
        if cartesian is not None:
            row_data["cartesian_check"] = cartesian

        row_data = list(row_data.values())
        self._data["circle"].append_row(row_data)

    # ==================================================
    def add_torus(
        self,
        normal=None,
        size=None,
        width=None,
        color=None,
        cartesian=None,
        opacity=None,
        position=None,
        cell=None,
        name=None,
        label=None,
        margin=None,
        show=None,
        show_label=None,
    ):
        """
        Add torus.

        Args:
            normal (str, optional): torus normal vector. (default: [0,0,1])
            size (float, optional): torus size. (default: 0.5)
            width (float, optional): torus width. (default: 0.15)
            color (str, optional): torus color. (default: cantaloupe)
            cartesian (bool, optional): cartesian coordinate for normal ? (default: True)
            opacity (float, optional): opacity, [0,1]. (default: 1.0)
            position (str, optional): position in cell, [x,y,z]. (default: [0,0,0])
            cell (str, optional): cell, [nx,ny,nz]. (default: [0,0,0])
            name (str, optional): name of group. (default: untitled)
            label (str, optional): label. (default: label)
            margin (int, optional): label margin. (default: 3)
            show (bool, optional): show the object ? (default: True)
            show_label (bool, optional): show the label ? (default: preference label.default_check if label is given, else False)

        Note:
            - if keyword is None, default value is used.
        """
        row_data = self.set_common_row_data("torus", opacity, position, cell, name, label, margin, show, show_label)

        if normal is not None:
            if isinstance(normal, np.ndarray):
                normal = normal.tolist()
            row_data["normal"] = convert_to_str(normal)
        if size is not None:
            row_data["size"] = convert_to_str(size)
        if width is not None:
            row_data["width"] = convert_to_str(width)
        if color is not None:
            row_data["color"] = convert_to_str(color)
        if cartesian is not None:
            row_data["cartesian_check"] = cartesian

        row_data = list(row_data.values())
        self._data["torus"].append_row(row_data)

    # ==================================================
    def add_ellipsoid(
        self,
        normal=None,
        x_size=None,
        y_size=None,
        z_size=None,
        color=None,
        cartesian=None,
        opacity=None,
        position=None,
        cell=None,
        name=None,
        label=None,
        margin=None,
        show=None,
        show_label=None,
    ):
        """
        Add ellipsoid.

        Args:
            normal (str, optional): ellipsoid normal vector. (default: [0,0,1])
            x_size (float, optional): ellipsoid x size. (default: 0.5)
            y_size (float, optional): ellipsoid y size. (default: 0.4)
            z_size (float, optional): ellipsoid z size. (default: 0.3)
            color (str, optional): ellipsoid color. (default: cornflowerblue)
            cartesian (bool, optional): cartesian coordinate for normal ? (default: True)
            opacity (float, optional): opacity, [0,1]. (default: 1.0)
            position (str, optional): position in cell, [x,y,z]. (default: [0,0,0])
            cell (str, optional): cell, [nx,ny,nz]. (default: [0,0,0])
            name (str, optional): name of group. (default: untitled)
            label (str, optional): label. (default: label)
            margin (int, optional): label margin. (default: 3)
            show (bool, optional): show the object ? (default: True)
            show_label (bool, optional): show the label ? (default: preference label.default_check if label is given, else False)

        Note:
            - if keyword is None, default value is used.
        """
        row_data = self.set_common_row_data("ellipsoid", opacity, position, cell, name, label, margin, show, show_label)

        if normal is not None:
            if isinstance(normal, np.ndarray):
                normal = normal.tolist()
            row_data["normal"] = convert_to_str(normal)
        if x_size is not None:
            row_data["x_size"] = convert_to_str(x_size)
        if y_size is not None:
            row_data["y_size"] = convert_to_str(y_size)
        if z_size is not None:
            row_data["z_size"] = convert_to_str(z_size)
        if color is not None:
            row_data["color"] = convert_to_str(color)
        if cartesian is not None:
            row_data["cartesian_check"] = cartesian

        row_data = list(row_data.values())
        self._data["ellipsoid"].append_row(row_data)

    # ==================================================
    def add_toroid(
        self,
        normal=None,
        size=None,
        width=None,
        x_scale=None,
        y_scale=None,
        z_scale=None,
        ring_shape=None,
        tube_shape=None,
        color=None,
        cartesian=None,
        opacity=None,
        position=None,
        cell=None,
        name=None,
        label=None,
        margin=None,
        show=None,
        show_label=None,
    ):
        """
        Add toroid.

        Args:
            normal (str, optional): toroid normal vector. (default: [0,0,1])
            size (float, optional): toroid size. (default: 0.5)
            width (float, optional): toroid width. (default: 0.15)
            x_scale (float, optional): toroid x scale. (default: 1.0)
            y_scale (float, optional): toroid y scale. (default: 1.0)
            z_scale (float, optional): toroid z scale. (default: 1.0)
            ring_shape (float, optional): toroid ring shape. (default: 0.3)
            tube_shape (float, optional): toroid tube shape. (default: 0.3)
            color (str, optional): toroid color. (default: tan)
            cartesian (bool, optional): cartesian coordinate for normal ? (default: True)
            opacity (float, optional): opacity, [0,1]. (default: 1.0)
            position (str, optional): position in cell, [x,y,z]. (default: [0,0,0])
            cell (str, optional): cell, [nx,ny,nz]. (default: [0,0,0])
            name (str, optional): name of group. (default: untitled)
            label (str, optional): label. (default: label)
            margin (int, optional): label margin. (default: 3)
            show (bool, optional): show the object ? (default: True)
            show_label (bool, optional): show the label ? (default: preference label.default_check if label is given, else False)

        Note:
            - if keyword is None, default value is used.
        """
        row_data = self.set_common_row_data("toroid", opacity, position, cell, name, label, margin, show, show_label)

        if normal is not None:
            if isinstance(normal, np.ndarray):
                normal = normal.tolist()
            row_data["normal"] = convert_to_str(normal)
        if size is not None:
            row_data["size"] = convert_to_str(size)
        if width is not None:
            row_data["width"] = convert_to_str(width)
        if x_scale is not None:
            row_data["x_scale"] = convert_to_str(x_scale)
        if y_scale is not None:
            row_data["y_scale"] = convert_to_str(y_scale)
        if z_scale is not None:
            row_data["z_scale"] = convert_to_str(z_scale)
        if ring_shape is not None:
            row_data["ring_shape"] = convert_to_str(ring_shape)
        if tube_shape is not None:
            row_data["tube_shape"] = convert_to_str(tube_shape)
        if color is not None:
            row_data["color"] = convert_to_str(color)
        if cartesian is not None:
            row_data["cartesian_check"] = cartesian

        row_data = list(row_data.values())
        self._data["toroid"].append_row(row_data)

    # ==================================================
    def add_box(
        self,
        a1=None,
        a2=None,
        a3=None,
        width=None,
        edge=None,
        edge_color=None,
        wireframe=None,
        color=None,
        cartesian=None,
        opacity=None,
        position=None,
        cell=None,
        name=None,
        label=None,
        margin=None,
        show=None,
        show_label=None,
    ):
        """
        Add box.

        Args:
            a1 (str, optional): box a1 vector. (default: [1,0,0])
            a2 (str, optional): box a2 vector. (default: [0,1,0])
            a3 (str, optional): box a3 vector. (default: [0,0,1])
            width (float, optional): edge width. (default: 2.0)
            edge (bool, optional): edge ? (default: True)
            edge_color (str, optional): edge color. (default: black)
            wireframe (bool, optional): wireframe ? (default: False)
            color (str, optional): box color. (default: yellowgreen)
            cartesian (bool, optional): cartesian coordinate for shape ? (default: False)
            opacity (float, optional): opacity, [0,1]. (default: 1.0)
            position (str, optional): position in cell, [x,y,z]. (default: [0,0,0])
            cell (str, optional): cell, [nx,ny,nz]. (default: [0,0,0])
            name (str, optional): name of group. (default: untitled)
            label (str, optional): label. (default: label)
            margin (int, optional): label margin. (default: 3)
            show (bool, optional): show the object ? (default: True)
            show_label (bool, optional): show the label ? (default: preference label.default_check if label is given, else False)

        Note:
            - if keyword is None, default value is used.
        """
        row_data = self.set_common_row_data("box", opacity, position, cell, name, label, margin, show, show_label)

        if a1 is not None:
            if isinstance(a1, np.ndarray):
                a1 = a1.tolist()
            row_data["a1"] = convert_to_str(a1)
        if a2 is not None:
            if isinstance(a2, np.ndarray):
                a2 = a2.tolist()
            row_data["a2"] = convert_to_str(a2)
        if a3 is not None:
            if isinstance(a3, np.ndarray):
                a3 = a3.tolist()
            row_data["a3"] = convert_to_str(a3)
        if width is not None:
            row_data["width"] = convert_to_str(width)
        if edge is not None:
            row_data["edge_check"] = edge
        if edge_color is not None:
            row_data["edge_color"] = convert_to_str(edge_color)
        if wireframe is not None:
            row_data["wireframe_check"] = wireframe
        if color is not None:
            row_data["color"] = convert_to_str(color)
        if cartesian is not None:
            row_data["cartesian_check"] = cartesian

        row_data = list(row_data.values())
        self._data["box"].append_row(row_data)

    # ==================================================
    def add_polygon(
        self,
        point=None,
        connectivity=None,
        width=None,
        edge=None,
        edge_color=None,
        wireframe=None,
        color=None,
        cartesian=None,
        opacity=None,
        position=None,
        cell=None,
        name=None,
        label=None,
        margin=None,
        show=None,
        show_label=None,
    ):
        """
        Add polygon.

        Args:
            point (str, optional): polygon vertex points. (default: [[0,0,0],[0.8,0,0],[0,0.6,0],[0,0,0.4],[0.6,0.6,0]])
            connectivity (str, optional): connectivity. (default: [[0,1,4,2],[0,1,3],[1,4,3],[2,0,3],[2,3,4]])
            width (float, optional): edge width. (default: 2.0)
            edge (bool, optional): edge ? (default: True)
            edge_color (str, optional): edge color. (default: black)
            wireframe (bool, optional): wireframe ? (default: False)
            color (str, optional): polygon color. (default: aluminum)
            cartesian (bool, optional): cartesian coordinate for shape ? (default: False)
            opacity (float, optional): opacity, [0,1]. (default: 1.0)
            position (str, optional): position in cell, [x,y,z]. (default: [0,0,0])
            cell (str, optional): cell, [nx,ny,nz]. (default: [0,0,0])
            name (str, optional): name of group. (default: untitled)
            label (str, optional): label. (default: label)
            margin (int, optional): label margin. (default: 3)
            show (bool, optional): show the object ? (default: True)
            show_label (bool, optional): show the label ? (default: preference label.default_check if label is given, else False)

        Note:
            - if keyword is None, default value is used.
        """
        row_data = self.set_common_row_data("polygon", opacity, position, cell, name, label, margin, show, show_label)

        if point is not None:
            if isinstance(point, np.ndarray):
                point = point.tolist()
            row_data["point"] = convert_to_str(point)
        if connectivity is not None:
            if isinstance(connectivity, np.ndarray):
                connectivity = connectivity.tolist()
            row_data["connectivity"] = convert_to_str(connectivity)
        if width is not None:
            row_data["width"] = convert_to_str(width)
        if edge is not None:
            row_data["edge_check"] = edge
        if edge_color is not None:
            row_data["edge_color"] = convert_to_str(edge_color)
        if wireframe is not None:
            row_data["wireframe_check"] = wireframe
        if color is not None:
            row_data["color"] = convert_to_str(color)
        if cartesian is not None:
            row_data["cartesian_check"] = cartesian

        row_data = list(row_data.values())
        self._data["polygon"].append_row(row_data)

    # ==================================================
    def add_spline(
        self,
        point=None,
        width=None,
        n_interp=None,
        closed=None,
        natural=None,
        arrow1=None,
        arrow2=None,
        tip_R=None,
        tip_length=None,
        color=None,
        cartesian=None,
        opacity=None,
        position=None,
        cell=None,
        name=None,
        label=None,
        margin=None,
        show=None,
        show_label=None,
    ):
        """
        Add spline.

        Args:
            point (str, optional): spline vertex points. (default: [[0,0,0],[1,0,1],[0,1,2]])
            width (float, optional): spline width. (default: 0.01)
            n_interp (int, optional): spline interpolation points. (default: 500)
            closed (bool, optional): closed curve ? (default: False)
            natural (bool, optional): natural edge ? (default: True)
            arrow1 (bool, optional): arrow (tail side) ? (default: False)
            arrow2 (bool, optional): arrow (head side) ? (default: False)
            tip_R (float, optional): arrow tip radius. (default: 2.0)
            tip_length (float, optional): arrow tip length. (default: 0.1)
            color (str, optional): spline color. (default: banana)
            cartesian (bool, optional): cartesian coordinate for point ? (default: True)
            opacity (float, optional): opacity, [0,1]. (default: 1.0)
            position (str, optional): position in cell, [x,y,z]. (default: [0,0,0])
            cell (str, optional): cell, [nx,ny,nz]. (default: [0,0,0])
            name (str, optional): name of group. (default: untitled)
            label (str, optional): label. (default: label)
            margin (int, optional): label margin. (default: 3)
            show (bool, optional): show the object ? (default: True)
            show_label (bool, optional): show the label ? (default: preference label.default_check if label is given, else False)

        Note:
            - if keyword is None, default value is used.
        """
        row_data = self.set_common_row_data("spline", opacity, position, cell, name, label, margin, show, show_label)

        if point is not None:
            if isinstance(point, np.ndarray):
                point = point.tolist()
            row_data["point"] = convert_to_str(point)
        if width is not None:
            row_data["width"] = convert_to_str(width)
        if n_interp is not None:
            row_data["n_interp"] = convert_to_str(n_interp)
        if closed is not None:
            row_data["closed_check"] = closed
        if natural is not None:
            row_data["natural_check"] = natural
        if arrow1 is not None:
            row_data["arrow1_check"] = arrow1
        if arrow2 is not None:
            row_data["arrow2_check"] = arrow2
        if tip_R is not None:
            row_data["tip R"] = convert_to_str(tip_R)
        if tip_length is not None:
            row_data["tip length"] = convert_to_str(tip_length)
        if color is not None:
            row_data["color"] = convert_to_str(color)
        if cartesian is not None:
            row_data["cartesian_check"] = cartesian

        row_data = list(row_data.values())
        self._data["spline"].append_row(row_data)

    # ==================================================
    def add_spline_t(
        self,
        point=None,
        t_range=None,
        width=None,
        n_interp=None,
        closed=None,
        natural=None,
        arrow1=None,
        arrow2=None,
        tip_R=None,
        tip_length=None,
        color=None,
        cartesian=None,
        opacity=None,
        position=None,
        cell=None,
        name=None,
        label=None,
        margin=None,
        show=None,
        show_label=None,
    ):
        """
        Add spline (parametric).

        Args:
            point (str, optional): spline function vector in terms of t. (default: [cos(2 pi t), sin(2 pi t), t/2])
            t_range (str, optional): spline t range [t0,t1,dt]. (default: [0,1,0.05])
            width (float, optional): spline width. (default: 0.01)
            n_interp (int, optional): spline interpolation points. (default: 500)
            closed (bool, optional): closed curve ? (default: False)
            natural (bool, optional): natural edge ? (default: True)
            arrow1 (bool, optional): arrow (tail side) ? (default: False)
            arrow2 (bool, optional): arrow (head side) ? (default: False)
            tip_R (float, optional): arrow tip radius. (default: 2.0)
            tip_length (float, optional): arrow tip length. (default: 0.1)
            color (str, optional): splline color. (default: crimson)
            cartesian (bool, optional): cartesian coordinate for point ? (default: True)
            opacity (float, optional): opacity, [0,1]. (default: 1.0)
            position (str, optional): position in cell, [x,y,z]. (default: [0,0,0])
            cell (str, optional): cell, [nx,ny,nz]. (default: [0,0,0])
            name (str, optional): name of group. (default: untitled)
            label (str, optional): label. (default: label)
            margin (int, optional): label margin. (default: 3)
            show (bool, optional): show the object ? (default: True)
            show_label (bool, optional): show the label ? (default: preference label.default_check if label is given, else False)

        Note:
            - if keyword is None, default value is used.
        """
        row_data = self.set_common_row_data("spline_t", opacity, position, cell, name, label, margin, show, show_label)

        if point is not None:
            row_data["point"] = point
        if t_range is not None:
            if isinstance(t_range, np.ndarray):
                t_range = t_range.tolist()
            row_data["t_range"] = convert_to_str(t_range)
        if width is not None:
            row_data["width"] = convert_to_str(width)
        if n_interp is not None:
            row_data["n_interp"] = convert_to_str(n_interp)
        if closed is not None:
            row_data["closed_check"] = closed
        if natural is not None:
            row_data["natural_check"] = natural
        if arrow1 is not None:
            row_data["arrow1_check"] = arrow1
        if arrow2 is not None:
            row_data["arrow2_check"] = arrow2
        if tip_R is not None:
            row_data["tip R"] = convert_to_str(tip_R)
        if tip_length is not None:
            row_data["tip length"] = convert_to_str(tip_length)
        if color is not None:
            row_data["color"] = convert_to_str(color)
        if cartesian is not None:
            row_data["cartesian_check"] = cartesian

        row_data = list(row_data.values())
        self._data["spline_t"].append_row(row_data)

    # ==================================================
    def add_text3d(
        self,
        text=None,
        size=None,
        view=None,
        depth=None,
        offset=None,
        color=None,
        opacity=None,
        position=None,
        cell=None,
        name=None,
        label=None,
        margin=None,
        show=None,
        show_label=None,
    ):
        """
        Add text 3d.

        Args:
            text (str, optional): text. (default: text)
            size (float, optional): text size. (default: 0.3)
            view (str, optional): text viewpoint. (default: [0,0,1])
            depth (float, optional): text depth. (default: 0.2)
            offset (str, optional): text offset. (default: [0,0,0])
            color (str, optional): text color. (default: iron)
            opacity (float, optional): opacity, [0,1]. (default: 1.0)
            position (str, optional): position in cell, [x,y,z]. (default: [0,0,0])
            cell (str, optional): cell, [nx,ny,nz]. (default: [0,0,0])
            name (str, optional): name of group. (default: untitled)
            label (str, optional): label. (default: label)
            margin (int, optional): label margin. (default: 3)
            show (bool, optional): show the object ? (default: True)
            show_label (bool, optional): show the label ? (default: preference label.default_check if label is given, else False)

        Note:
            - if keyword is None, default value is used.
        """
        row_data = self.set_common_row_data("text3d", opacity, position, cell, name, label, margin, show, show_label)

        if text is not None:
            row_data["text"] = text
        if size is not None:
            row_data["size"] = convert_to_str(size)
        if view is not None:
            if isinstance(view, np.ndarray):
                view = view.tolist()
            row_data["view"] = convert_to_str(view)
        if depth is not None:
            row_data["depth"] = convert_to_str(depth)
        if offset is not None:
            if isinstance(offset, np.ndarray):
                offset = offset.tolist()
            row_data["offset"] = convert_to_str(offset)
        if color is not None:
            row_data["color"] = convert_to_str(color)

        row_data = list(row_data.values())
        self._data["text3d"].append_row(row_data)

    # ==================================================
    def add_isosurface(
        self,
        data=None,
        value=None,
        surface=None,
        color=None,
        color_range=None,
        opacity=None,
        position=None,
        cell=None,
        name=None,
        label=None,
        margin=None,
        show=None,
        show_label=None,
    ):
        """
        Add isosurface.

        Args:
            data (str, optional): data (file) name for grid data. (default: "")
            value (str, optional): isosurface values. (default: [0.5])
            surface (str, optional): surface value name. (default: "")
            color (str, optional): text color. (default: white)
            color_range (str, optional): color range. (default: [0,1])
            opacity (float, optional): opacity, [0,1]. (default: 0.8)
            position (str, optional): position in cell, [x,y,z]. (default: [0,0,0])
            cell (str, optional): cell, [nx,ny,nz]. (default: [0,0,0])
            name (str, optional): name of group. (default: untitled)
            label (str, optional): label. (default: label)
            margin (int, optional): label margin. (default: 3)
            show (bool, optional): show the object ? (default: True)
            show_label (bool, optional): show the label ? (default: preference label.default_check if label is given, else False)

        Note:
            - if keyword is None, default value is used.
            - if filename is tuple, (name, dict), use dict data as name.
        """
        row_data = self.set_common_row_data("isosurface", opacity, position, cell, name, label, margin, show, show_label)

        if data is None or data == "":
            row_data["data"] = ""
        else:
            if type(data) == tuple:
                name, dic = data
                row_data["data"] = name
                # a copy owned by QtDraw, so history can keep it, with Python values to be saved as text.
                self._isosurface_data[name] = to_plain(dic)
                self._isosurface_in_memory.add(name)
            else:
                row_data["data"] = self.set_isosurface_data(data)

        if surface is not None:
            row_data["surface"] = convert_to_str(surface)
        if value is not None:
            if isinstance(value, np.ndarray):
                value = value.tolist()
            row_data["value"] = convert_to_str(value)
        if color is not None:
            row_data["color"] = convert_to_str(color)
        if color_range is not None:
            if isinstance(color_range, np.ndarray):
                color_range = color_range.tolist()
            row_data["color_range"] = convert_to_str(color_range)

        row_data = list(row_data.values())
        self._data["isosurface"].append_row(row_data)

    # ==================================================
    def add_caption(
        self,
        caption=None,
        size=None,
        bold=None,
        color=None,
        position=None,
        cell=None,
        name=None,
        margin=None,
        show=None,
    ):
        """
        Add caption.

        Args:
            caption (str, optional): caption list. (default: [A,B,C])
            size (int, optional): caption size. (default: 18)
            bold (bool, optional): bold ? (default: True)
            color (str, optional): caption color. (default: black)
            position (str, optional): position of each caption. (default: [[0,0,0],[1,0,0],[1,1,0]])
            cell (str, optional): cell. (default: [0,0,0])
            name (str, optional): name of group. (default: untitled)
            margin (int, optional): label margin. (default: 3)
            show (bool, optional): show the object ? (default: True)

        Raises:
            ValueError: the number of captions differs from the number of positions.

        Note:
            - if keyword is None, default value is used.
        """
        row_data = self.set_common_row_data("caption", None, position, cell, name, None, margin, show, None)

        if caption is not None:
            row_data["caption"] = caption
        if _caption_labels(row_data["caption"], _parse_vector(row_data["position"])) is None:
            raise ValueError(f"one caption for each position is needed, e.g. [A,B,C] for 3 positions: {row_data['caption']}.")
        if size is not None:
            row_data["size"] = convert_to_str(size)
        if bold is not None:
            row_data["bold_check"] = bold
        if color is not None:
            row_data["color"] = convert_to_str(color)

        row_data = list(row_data.values())
        self._data["caption"].append_row(row_data)

    # ==================================================
    def add_text2d(
        self,
        caption=None,
        size=None,
        color=None,
        font=None,
        position=None,
        name=None,
        show=None,
    ):
        """
        Add text 2d.

        Args:
            caption (str, optional): caption. (default: text)
            size (int, optional): caption size. (default: 8)
            color (str, optional): caption color. (default: black)
            font (str, optional): caption font. (default: arial)
            position (str, optional): position in the window, [x,y,0], x and y from 0 to 1 (z is not used). (default: [0.02,0.95,0])
            name (str, optional): name of group. (default: untitled)
            show (bool, optional): show the object ? (default: True)

        Raises:
            ValueError: the position does not have three components.

        Note:
            - if keyword is None, default value is used.
        """
        row_data = self.set_common_row_data("text2d", None, position, None, name, None, None, show, None)
        if _parse_vector(row_data["position"]).shape != (3,):
            raise ValueError(f"position of text2d is [x,y,0] (fractions of the window): {row_data['position']}.")

        if caption is not None:
            row_data["caption"] = caption
        if size is not None:
            row_data["size"] = convert_to_str(size)
        if color is not None:
            row_data["color"] = convert_to_str(color)
        if font is not None:
            row_data["font"] = convert_to_str(font)

        row_data = list(row_data.values())
        self._data["text2d"].append_row(row_data)

    # ==================================================
    # io interface
    # ==================================================
    def load(self, filename):
        """
        Load all info.

        Args:
            filename (str): file name, relative to the current directory.

        Returns:
            - (list) -- cells that the table would reject, set to the defaults of their columns,
              [(object_type, row, column, value)] with the row counted from 1 (also in `replaced_cells`).

        Note:
            - data file names of isosurfaces in the file are relative to its directory; the current directory is not changed.
        """
        file = Path(filename).resolve()
        f = file.as_posix()

        # read (current data is kept if this fails).
        ver = None
        material = None
        if file.suffix == detail["extension"]:
            try:
                all_data = read_dict(f)
                ver = int(all_data["version"].split(".")[0])  # major version.
            except (OSError, MemoryError):  # e.g. missing file, as it is.
                raise
            except Exception as e:  # the parser's message is kept as the cause.
                raise ValueError(f"{file.name} is not a valid QtDraw file, it cannot be read.") from e
            if isinstance(all_data, dict) and all_data.get("multipie") and not check_multipie():  # version 1.
                raise Exception(f"{file.name} uses MultiPie. {multipie_message()}")
            if ver < 2:  # a temporary widget is needed to convert version 1.
                widget = PyVistaWidget(off_screen=True)
                try:
                    with widget._batch_render():  # the converter adds objects one by one.
                        all_data = convert_version3(all_data, ver, widget)
                finally:
                    _delete_temporary_widget(widget)
            elif ver < 3:
                all_data = convert_version3(all_data, ver, None)
            required = ["status", "preference", "camera", "data"]
        elif file.suffix in detail["ext_material"]:
            all_data, material = parse_draw(f)
            required = ["status", "preference"]
        else:
            raise Exception(f"cannot read {file.suffix} file.")

        missing = [key for key in required if not isinstance(all_data.get(key), dict)]
        if missing:
            raise Exception(f"cannot read {f}, missing {missing}.")
        if all_data["status"].get("multipie") and not check_multipie():  # not opened: saving would lose its MultiPie data.
            raise Exception(f"{file.name} uses MultiPie. {multipie_message()}")
        if material is None:
            for object_type, rows in all_data["data"].items():
                if object_type not in self._data.keys():
                    raise Exception(f"cannot read {f}, unknown object type '{object_type}'.")
                n = self._data[object_type].columnCount()
                if not isinstance(rows, list) or any(not isinstance(row, list) or len(row) != n for row in rows):
                    raise Exception(f"cannot read {f}, invalid data for '{object_type}'.")
            replaced = self._replace_invalid_cells(all_data["data"])
        else:
            replaced = []

        # set data (current data is restored if this fails).
        current = self._get_current_state()
        # rendered once, also after restoring the current data; a loaded drawing is kept if only its render fails.
        with self._batch_render(log_render_error=True):
            try:
                self._set_loaded_data(file, all_data, ver, material)
            except BaseException:
                try:
                    self._set_current_state(current)
                except Exception as e:  # keep original exception.
                    self.write_info(f"* failed to restore current data: {e}")
                raise
        # notify only after success, to keep data such as MultiPie panel on failure.
        loading, self._loading = self._loading, True  # the MultiPie data now belongs to the loaded file, and is kept.
        try:
            self.data_removed.emit()
        finally:
            self._loading = loading  # restore, also for a load started by a listener.

        self.replaced_cells = replaced
        if replaced:
            self.write_info(f"* {len(replaced)} invalid cells in {file.name} were set to the default values:")
            for object_type, row, column, value in replaced:
                self.write_info(f"  {object_type}, row {row}, {column}: {value!r}")
        return replaced

    # ==================================================
    def _replace_invalid_cells(self, data):
        """
        Set the cells that the table would reject to the defaults of their columns.

        Args:
            data (dict): object data read from a file, {object_type: [[data]]}, changed in place.

        Returns:
            - (list) -- replaced cells, [(object_type, row, column, value)] with the row counted from 1.

        :meta private:
        """
        replaced = []
        for object_type, rows in data.items():
            model = self._data[object_type]
            columns = list(object_default[object_type].keys())
            for i, row in enumerate(rows):
                for j, (vtype, option, default) in enumerate(zip(model.column_type, model.column_option, model.column_default)):
                    if not check_cell(vtype, option, row[j]):
                        replaced.append((object_type, i + 1, columns[j], row[j]))
                        row[j] = default
        return replaced

    # ==================================================
    @_batched
    def _set_loaded_data(self, file, all_data, ver, material):
        """
        Set loaded data.

        Args:
            file (Path): file name with absolute path.
            all_data (dict): all data.
            ver (int): major version for QtDraw file, None for material file.
            material (dict): material info. to draw, None for QtDraw file.

        :meta private:
        """
        f = file.as_posix()

        # data file names of the drawing are relative to its directory.
        self.set_model(file.stem)
        self._document_dir = file.parent

        self._tab_group_view.close()
        self._clear_rows()
        self.clear_info()
        if material is not None:
            draw(self, f, all_data, material)
        self.write_info(f"* read from {f}.")

        # set data.
        if "latex" in all_data["preference"].keys():  # deprecated for ver.2.5 or later.
            del all_data["preference"]["latex"]

        self.set_property(all_data["status"], all_data["preference"])

        multipie = all_data["status"].get("multipie", {})
        if multipie:
            self._mp_set_group(status=multipie, keep_crystal=True)  # the crystal and the cell of the file.

        if material is None:
            if "distance" in all_data["camera"]:
                del all_data["camera"]["distance"]
            self.add_data(all_data["data"])
            self.set_camera_info(all_data["camera"])
            if ver < 2:
                self.reset_camera()
        else:
            self.set_view()

    # ==================================================
    def document_snapshot(self):
        """
        Snapshot of the document for undo.

        Returns:
            - (dict) -- {"doc": rows, status and MultiPie status (copy), "grids": isosurface data used by rows,
              "in_memory": names of those data given without a file}.

        :meta private:
        """
        status = {key: self._status.get(key) for key in DOCUMENT_STATUS}
        multipie = self._mp_data.status if self._mp_data is not None else {}
        doc = copy.deepcopy({"data": self.get_data_dict(), "status": status, "multipie": multipie})
        names = {row[COLUMN_ISOSURFACE_FILE] for row in doc["data"].get("isosurface", [])}
        grids = {name: self._isosurface_data[name] for name in names if name in self._isosurface_data}
        in_memory = self._isosurface_in_memory & grids.keys()
        return {"doc": doc, "grids": grids, "in_memory": in_memory}

    # ==================================================
    def rebase_snapshot(self, snapshot, old_dir, new_dir):
        """
        Snapshot whose isosurface data file names are relative to a new directory, as save() does.

        Args:
            snapshot (dict): snapshot from document_snapshot().
            old_dir (Path): directory the names are relative to.
            new_dir (Path): new directory.

        Returns:
            - (dict) -- snapshot (the same object if nothing changes; grids are shared).

        :meta private:
        """
        rows = snapshot["doc"]["data"].get("isosurface", [])
        names = {row[COLUMN_ISOSURFACE_FILE] for row in rows} - {""}
        rename = isosurface_rename(names, snapshot["in_memory"], Path(old_dir).resolve(), Path(new_dir).resolve())
        if not rename:
            return snapshot
        doc = copy.deepcopy(snapshot["doc"])
        for row in doc["data"]["isosurface"]:
            row[COLUMN_ISOSURFACE_FILE] = rename.get(row[COLUMN_ISOSURFACE_FILE], row[COLUMN_ISOSURFACE_FILE])
        grids = {rename.get(name, name): grid for name, grid in snapshot["grids"].items()}
        return {"doc": doc, "grids": grids, "in_memory": set(snapshot["in_memory"])}

    # ==================================================
    @_batched
    def restore_document(self, snapshot):
        """
        Restore a document snapshot (camera, view settings and preferences are kept).

        Args:
            snapshot (dict): snapshot from document_snapshot().

        :meta private:
        """
        doc = copy.deepcopy(snapshot["doc"])
        camera = self.get_camera_info()
        view = {key: copy.deepcopy(self._status[key]) for key in self._status if key not in DOCUMENT_STATUS}

        table_visible = self._tab_group_view.isVisible()
        self._tab_group_view.close()
        self._clear_rows()
        self._isosurface_data = dict(snapshot["grids"])
        self._isosurface_in_memory = set(snapshot["in_memory"])
        if doc["multipie"]:
            self.mp_set_group(status=doc["multipie"])  # also sets axis and cell view, restored below.
        else:
            self._mp_data = None
        self._status.update(view)
        self._status.update(doc["status"])
        self.set_additional_status()
        self.refresh()
        self.add_data(doc["data"])
        self.set_camera_info(camera)
        if table_visible:
            self._tab_group_view.show()

    # ==================================================
    def _get_current_state(self):
        """
        Get current state to restore it when loading fails.

        Returns:
            - (dict) -- current state.

        :meta private:
        """
        return {
            "document_dir": self._document_dir,
            "data": self.get_data_dict(),
            "status": copy.deepcopy(self._status),
            "preference": copy.deepcopy(self._preference),
            "camera": self.get_camera_info(),
            "isosurface": dict(self._isosurface_data),
            "isosurface_in_memory": set(self._isosurface_in_memory),
            "multipie": self._mp_data,
        }

    # ==================================================
    @_batched
    def _set_current_state(self, state):
        """
        Set state obtained by _get_current_state.

        Args:
            state (dict): state.

        :meta private:
        """
        self._document_dir = state["document_dir"]
        self._clear_rows()
        self.clear_info()
        self._isosurface_data = state["isosurface"]
        self._isosurface_in_memory = state["isosurface_in_memory"]
        self._mp_data = state["multipie"]
        self.set_property(state["status"], state["preference"])
        self.add_data(state["data"])
        self.set_camera_info(state["camera"])

    # ==================================================
    def get_data_dict(self, home_cell=False):
        """
        Get data dict.

        Args:
            home_cell (bool, optional): home cell only ?

        Returns:
            - (dict) -- data dict, {object_type: [[data]]}.

        :meta private:
        """
        center_cell = "[0,0,0]"

        data = {}
        for object_type, model in self._data.items():
            lst = np.array(model.tolist(), dtype=object)
            if len(lst) > 0:
                if home_cell:
                    lst = lst[np.char.strip(lst[:, COLUMN_CELL].astype(str)) == center_cell]
                lst[:, COLUMN_NAME_ACTOR] = ""
                lst[:, COLUMN_LABEL_ACTOR] = ""
                data[object_type] = lst.tolist()

        return data

    # ==================================================
    def restore(self):
        """
        Restore data and status from backup.

        :meta private:
        """
        if self._backup is None:
            return

        status = self._backup["status"]
        preference = self._backup["preference"]
        camera = self._backup["camera"]
        data = self._backup["data"]

        self._clear_rows()
        self.set_property(status, preference)
        self.set_camera_info(camera)
        self.add_data(data)
        self.refresh()

    # ==================================================
    def save_current(self):
        """
        Save current data and stutus into self._backup.

        :meta private:
        """
        all_data = {
            "version": __version__,
            "data": self.get_data_dict(),
            "status": self._status,
            "preference": self._preference,
            "camera": self.get_camera_info(),
        }

        self._backup = copy.deepcopy(all_data)

    # ==================================================
    def save(self, filename, formatted=True):
        """
        save all info.

        Args:
            filename (str): file name, relative to the current directory.
            formatted (bool, optional): format the file by black (if available) ? False skips it, e.g. when many files
                are written by a script (black runs as a subprocess for each file).

        Note:
            - data file names of isosurfaces are made relative to the directory of the file, and data given
              without a file is written there. These files and the drawing are written one by one (each atomically):
              if writing fails, data files written before stay, and an existing data file may already be replaced.
        """
        given = Path(filename).absolute()  # the name (also of a symbolic link) gives the model name.
        file = given.resolve()  # written to the target of a symbolic link; data are relative to its directory.
        if not file.parent.is_dir():
            raise FileNotFoundError(f"no directory {file.parent}.")
        self.set_model(given.stem)
        self._rebase_isosurface_data(self.document_dir(), file.parent)
        self._document_dir = file.parent

        # set self._backup.
        self.save_current()
        # remove temp. info.
        if "plus" in self._backup["status"].keys():
            del self._backup["status"]["plus"]

        isosurface = self._backup["data"].get("isosurface")
        if isosurface and len(isosurface) > 0:
            for name in {iso[COLUMN_ISOSURFACE_FILE] for iso in isosurface}:
                # imported .xsf is a source file, and is read again when loaded.
                if name == "" or Path(name).suffix == ".xsf" or name not in self._isosurface_data:
                    continue
                # data read from a file is not written again: the file is the source, wherever it is.
                if name not in self._isosurface_in_memory and (file.parent / name).exists():
                    continue
                write_text_atomic(file.parent / name, str(self._isosurface_data[name]) + "\n")

        if self._mp_data is not None:
            self._backup["status"]["multipie"] = self._mp_data.status

        # write.
        file = file.as_posix()
        header = "\nQtDraw data file in Python dict format.\n"
        text = '"""' + header + '"""\n' + str(self._backup) + "\n"
        if formatted:
            text = format_text(text)
        write_text_atomic(file, text)

        self.write_info(f"* write to {file}.")

    # ==================================================
    def _rebase_isosurface_data(self, old_dir, new_dir):
        """
        Make isosurface data file names relative to a new directory.

        Args:
            old_dir (Path): directory the names are relative to.
            new_dir (Path): new directory.

        Note:
            - names of existing files are changed, e.g. "a.xsf" -> "../work/a.xsf".
            - names of data given without a file are kept; save() writes the data to the new directory.

        :meta private:
        """
        old_dir = Path(old_dir).resolve()
        new_dir = Path(new_dir).resolve()  # compare and relate real paths, also through symbolic links.
        if old_dir == new_dir:
            return

        # all rows, also those grouped under a parent row.
        model = self._data["isosurface"]
        root = model.invisibleRootItem()
        indexes = []
        for parent_row in range(root.rowCount()):
            item = root.child(parent_row)
            if item.hasChildren():
                indexes += [item.child(row).index() for row in range(item.rowCount())]
            else:
                indexes.append(item.index())

        names = {model.get_row_data(index)[COLUMN_ISOSURFACE_FILE] for index in indexes} - {""}
        rename = isosurface_rename(names, self._isosurface_in_memory, old_dir, new_dir)
        if not rename:
            return

        for index in indexes:
            name = model.get_row_data(index)[COLUMN_ISOSURFACE_FILE]
            if name in rename:
                model.set_row_data(index, COLUMN_ISOSURFACE_FILE, rename[name])
        self._isosurface_data = {rename.get(name, name): data for name, data in self._isosurface_data.items()}

    # ==================================================
    def save_screenshot(self, filename):
        """
        Save screenshot to file.

        Args:
            filename (str): file name, extension is one of image or vector file types.
        """
        file = Path(filename)
        f = file.resolve().as_posix()

        if file.suffix in detail["image_file"]:
            self.screenshot(f, transparent_background=True)
        elif file.suffix in detail["vector_file"]:
            self.save_graphic(f, "")
        else:
            raise ValueError(f"unsupported file type '{file.suffix}' for screenshot.")

        self.write_info(f"* write screenshot to {f}.")

    # ==================================================
    def write_info(self, text):
        """
        Write text message (emit message signal).

        Args:
            text (str): message.

        :meta private:
        """
        self.message.emit(text)

    # ==================================================
    # widget control.
    # ==================================================
    def set_property(self, status=None, preference=None):
        """
        Set status and preference.

        Args:
            status (dict, optional): status.
            preference (dict, optional): preference.

        :meta private:
        """
        if status is not None:
            self._status.update(status)
        self.set_additional_status()

        if preference is not None:
            for key, value in preference.items():
                for k, v in value.items():
                    if key == "general" and k == "style":  # no longer a preference (always fusion), e.g. in old files.
                        continue
                    self._preference[key][k] = v

        if status is not None or preference is not None:
            self.refresh()
            self.redraw()

    # ==================================================
    def update_status(self, key, value):
        """
        Update status.

        Args:
            key (str): status key.
            value (Any): value.

        :meta private:
        """
        self.set_property(status={key: value})

    # ==================================================
    def update_preference(self, category, key, value):
        """
        Update preference.

        Args:
            category (str): category.
            key (str): status key.
            value (Any): value.

        :meta private:
        """
        self.set_property(preference={category: {key: value}})

    # ==================================================
    def refresh(self):
        """
        Refresh widget setting.

        :meta private:
        """
        self.set_parallel_projection()
        self.set_grid()
        self.set_axis()
        self.set_cell()
        self.set_light()
        self.set_latex()
        self.set_bar()

    # ==================================================
    # propery
    # ==================================================
    @property
    def a1(self):
        """
        Get a1 unit vector.

        Returns:
            - (list) -- a1 unit vector.
        """
        return self.A_matrix[0:3, 0]

    # ==================================================
    @property
    def a2(self):
        """
        Get a2 unit vector.

        Returns:
            - (list) -- a2 unit vector.
        """
        return self.A_matrix[0:3, 1]

    # ==================================================
    @property
    def a3(self):
        """
        Get a3 unit vector.

        Returns:
            - (list) -- a3 unit vector.
        """
        return self.A_matrix[0:3, 2]

    # ==================================================
    @property
    def origin(self):
        """
        Get origin.

        Returns:
            - (list) -- origin.
        """
        return self._status["origin"]

    # ==================================================
    @property
    def cell_volume(self):
        """
        Get cell volume.

        Returns:
            - (float) -- unit cell volume.
        """
        a1 = self.A_matrix[0:3, 0]
        a2 = self.A_matrix[0:3, 1]
        a3 = self.A_matrix[0:3, 2]

        volume = np.abs(np.dot(a1, np.cross(a2, a3)))
        return volume

    # ==================================================
    @property
    def A_matrix(self):
        """
        Get transform matrix.

        Returns:
            - (numpy.ndarray) -- primitive vectors in each column (4x4).
        """
        A = np.array(self._status["plus"]["A"], dtype=np.float64)

        return A

    # ==================================================
    @property
    def A_matrix_norm(self):
        """
        Get transform matrix (normalized).

        Returns:
            - (numpy.ndarray) -- primitive vectors in each column (4x4).
        """
        A = self.A_matrix
        A = A / np.linalg.norm(A, axis=0)

        return A

    # ==================================================
    @property
    def G_matrix(self):
        """
        Get metric matrix.

        Returns:
            - (numpy.ndarray) -- metric matrix (4x4).
        """
        A = self.A_matrix
        G = A.T @ A

        return G

    # ==================================================
    @property
    def actor_list(self):
        """
        Get list of actor.

        Returns:
            - (list) -- actor names, [str].

        :meta private:
        """
        return list(self.actors.keys())

    # ==================================================
    @property
    def window_title(self):
        """
        Get window title.

        Returns:
            - (str) -- window title.
        """
        model = self._status["model"]
        return f"QtDraw - {model}"

    # ==================================================
    @property
    def copyright(self):
        """
        Copyright string.

        Returns:
            - (str) -- copyright string.
        """
        cr = f"Version {__version__}, Copyright (C) {__date__} by {__author__}"
        return cr

    # ==================================================
    # set status
    # ==================================================
    def set_model(self, name=None):
        """
        Set model name.

        Args:
            name (str, optional): model name.

        Note:
            - if name is None, default is used.
        """
        if name is not None:
            self._status["model"] = name

    # ==================================================
    def set_crystal(self, crystal=None):
        """
        Set crystal.

        Args:
            crystal (str, optional): crystal, "triclinic/monoclinic/orthorhombic/tetragonal/trigonal/hexagonal/cubic".

        Note:
            - if crystal is None, default is used.
            - set unit cell.
        """
        if crystal is not None:
            self._status["crystal"] = crystal

        self.set_unit_cell()
        self.document_changed.emit()
        self.status_changed.emit()

    # ==================================================
    def set_origin(self, origin=None):
        """
        Set origin.

        Args:
            origin (list or str, optional): origin.

        Note:
            - if origin is None, default is used.
            - set cell.
        """
        if origin is not None:
            if type(origin) == str:
                origin = convert_str_vector(origin, transform=False).tolist()
            self._status["origin"] = origin

        self.set_cell()
        self.document_changed.emit()
        self.status_changed.emit()

    # ==================================================
    def set_unit_cell(self, cell=None):
        """
        Set unit cell.

        Args:
            cell (dict, optional): unit cell, {a, b, c, alpha, beta, gamma}.

        Note:
            - if cell is None, default is used.
            - set cell.
        """
        if cell is not None:
            self._status["cell"].update(cell)

        self.set_additional_status()

        self.set_cell()
        self.redraw()
        self.document_changed.emit()
        self.status_changed.emit()

    # ==================================================
    def set_clip(self, mode=None):
        """
        Set clip mode.

        Args:
            mode (bool, optional): clip object ?

        Note:
            - if mode is None, default is used.
        """
        if mode is None:
            mode = self._status["clip"]
        else:
            self._status["clip"] = mode

        if mode:
            self.hide_outside_actor()
        else:
            self.show_outside_actor()
        self.document_changed.emit()
        self.status_changed.emit()

    # ==================================================
    def hide_outside_actor(self):
        """
        Hide actors outside the range.

        :meta private:
        """
        lower = self._status["lower"]
        upper = self._status["upper"]
        actors = self.actors  # dict of all actors is created for each access.
        for object_type, model in self._data.items():
            if object_type != "text2d":
                value = np.array(model.tolist(), dtype=object)
                if len(value) > 0:
                    name_actor = value[:, COLUMN_NAME_ACTOR]
                    if object_type == "caption":  # each caption has its own number of positions.
                        idx = [
                            i
                            for i, (p, c) in enumerate(zip(value[:, COLUMN_POSITION], value[:, COLUMN_CELL]))
                            if self._caption_outside(p, c, lower, upper)
                        ]
                    else:
                        point = "[" + ",".join(value[:, COLUMN_POSITION]) + "]"
                        cell = "[" + ",".join(value[:, COLUMN_CELL]) + "]"
                        point = convert_str_vector(point, cell, False)
                        idx = get_outside_box(point, lower, upper)
                    hide = name_actor[idx]
                    for actor_name in hide:
                        if actor_name != "":
                            actor = actors[actor_name]
                            actor.SetVisibility(False)
                            # self.hide_action(actor)
                    if object_type != "caption":
                        label_actor = value[:, COLUMN_LABEL_ACTOR][idx]
                        for i in label_actor:
                            if i != "":
                                actors[i].SetVisibility(False)

    # ==================================================
    @staticmethod
    def _caption_outside(position, cell, lower, upper):
        """
        Are all positions of a caption outside the range ?

        Args:
            position (str): position(s), str([float]) or str([[float]]).
            cell (str): cell, str([int]).
            lower (list): lower bound.
            upper (list): upper bound.

        Returns:
            - (bool) -- all outside ?

        :meta private:
        """
        point = np.atleast_2d(convert_str_vector(position, cell, False))
        return len(get_outside_box(point, lower, upper)) == len(point)

    # ==================================================
    def clip_actor(self, position, cell, name_actor, label_actor):
        """
        Clip actor.

        Args:
            position (str): position.
            cell (str): cell.
            name_actor (str): name actor.
            label_actor (str): label actor.

        :meta private:
        """
        if not self._status["clip"]:
            return

        lower = self._status["lower"]
        upper = self._status["upper"]
        point = "[" + position + "]"
        cell = "[" + cell + "]"
        point = convert_str_vector(point, cell, False)
        idx = get_outside_box(point, lower, upper)
        if len(idx) > 0 and name_actor != "":
            self.actors[name_actor].SetVisibility(False)
        if label_actor is not None and len(idx) > 0 and label_actor != "":
            self.actors[label_actor].SetVisibility(False)

    # ==================================================
    def show_outside_actor(self):
        """
        Show actors outside the range.

        :meta private:
        """
        actors = self.actors  # dict of all actors is created for each access.
        for object_type, model in self._data.items():
            if object_type != "text2d":
                value = np.array(model.tolist(), dtype=object)
                if len(value) > 0:
                    name_actor = value[:, COLUMN_NAME_ACTOR]
                    name_actor_check = value[:, COLUMN_NAME_CHECK].astype(bool)
                    idx = name_actor_check
                    show = name_actor[idx]
                    for actor_name in show:
                        if actor_name != "":  # a row that could not be drawn has no actor.
                            actor = actors[actor_name]
                            actor.SetVisibility(True)
                    if object_type != "caption":
                        label_actor_check = value[:, COLUMN_LABEL_CHECK].astype(bool)
                        idx = label_actor_check
                        label_actor = value[:, COLUMN_LABEL_ACTOR][idx]
                        for i in label_actor:
                            if i != "":
                                actors[i].SetVisibility(True)

    # ==================================================
    def set_repeat(self, mode=None):
        """
        Set repeat mode.

        Args:
            mode (bool, optional): repeat mode.

        Note:
            - if mode is None, default is used.
            - repeat data.
        """
        if mode is not None:
            self._status["repeat"] = mode

        self.repeat_data()
        self.document_changed.emit()
        self.status_changed.emit()

    # ==================================================
    def set_range(self, lower=None, upper=None):
        """
        Set cell range.

        Args:
            lower (list or str, optional): lower bound, [float].
            upper (list or str, optional): upper bound, [float].

        Note:
            - if lower/upper is None, default is used.
            - set cell.
        """
        if lower is None:
            lower = self._status["lower"]
        else:
            if type(lower) == str:
                lower = convert_str_vector(lower, transform=False).tolist()
            self._status["lower"] = lower
        if upper is None:
            upper = self._status["upper"]
        else:
            if type(upper) == str:
                upper = convert_str_vector(upper, transform=False).tolist()
            self._status["upper"] = upper

        for i in range(3):
            if lower[i] > upper[i]:
                lower[i], upper[i] = upper[i], lower[i]
        self._status["lower"] = lower
        self._status["upper"] = upper

        self.set_additional_status()

        self.set_cell()
        self.set_repeat()
        self.document_changed.emit()
        self.status_changed.emit()

    # ==================================================
    def set_view(self, view=None):
        """
        Set view point.

        Args:
            view (list or str, optional): view indices of [a1,a2,a3], [int].

        Note:
            - if view is None, default is used.
        """
        if view is None:
            view = detail["default_view"]
        elif type(view) == str:
            view = convert_str_vector(view, transform=False)
            view = view.astype(int).tolist()

        self._status["view"] = view
        self.camera_view.emit(view)

        if view == [0, 0, 0]:
            return

        # set view and viewup in cartesian coordinate.
        bounds = self.renderer.ComputeVisiblePropBounds()
        pos, focal, up = get_camera_params(view, self.A_matrix, self.camera, bounds)

        self.camera.position = pos
        self.camera.focal_point = focal
        self.camera.up = up

        self.reset_camera()

    # ==================================================
    def set_parallel_projection(self, mode=None):
        """
        Set parallel projection mode.

        Args:
            mode (bool, optional): use parallel projection ?

        Note:
            - if mode is None, default is used.
        """
        if mode is None:
            mode = self._status["parallel_projection"]
        else:
            self._status["parallel_projection"] = mode

        if mode:
            self.enable_parallel_projection()
        else:
            self.disable_parallel_projection()
        self.status_changed.emit()

    # ==================================================
    def set_grid(self, mode=None):
        """
        Set grid mode.

        Args:
            mode (bool, optional): use grid ?

        Note:
            - if mode is None, default is used.
        """
        if mode is None:
            mode = self._status["grid"]
        else:
            self._status["grid"] = mode

        if mode:
            self.show_grid(location="all", bounds=self.bounds)
        else:
            self.remove_bounds_axes()
            self.remove_bounding_box()
        self.status_changed.emit()

    # ==================================================
    def set_bar(self, mode=None):
        """
        Set scalar bar mode.

        Args:
            mode (bool, optional): show scalar bar ?

        Note:
            - if mode is None, default is used.
        """
        if mode is None:
            mode = self._status["bar"]
        else:
            self._status["bar"] = mode

        if mode:
            self.add_scalar_bar(
                vertical=detail["bar_vertical"],
                width=detail["bar_width"],
                height=detail["bar_height"],
                position_x=detail["bar_x"],
                position_y=detail["bar_y"],
                label_font_size=detail["bar_size"],
                fmt=detail["bar_format"],
            )
        elif self.scalar_bars:
            self.remove_scalar_bar()
        self.status_changed.emit()

    # ==================================================
    def set_axis(self, axis_type=None):
        """
        Set axis widget.

        Args:
            axis_type (str, optional): axis type, "on/axis/full/off".

        Note:
            - if axis_type is None, default is used.
        """
        label_size = self._preference["axis"]["size"]
        label_bold = self._preference["axis"]["bold"]
        label_italic = self._preference["axis"]["italic"]
        label_color = detail["label_color"]

        if axis_type is None:
            axis_type = self._status["axis_type"]
        else:
            self._status["axis_type"] = axis_type

        viewport = True
        self.remove_actor("axes_arrow_0")
        self.remove_actor("axes_arrow_1")
        self.remove_actor("axes_arrow_2")
        if axis_type == "on":
            label = self._preference["axis"]["label"]
        elif axis_type == "axis":
            label = None
        elif axis_type == "full":
            self.renderer.hide_axes()
            label = None
            viewport = False
        else:
            self.renderer.hide_axes()
            self.status_changed.emit()
            return

        create_axes_widget(
            self,
            self.A_matrix_norm,
            label=label,
            label_size=label_size,
            label_bold=label_bold,
            label_italic=label_italic,
            label_color=label_color,
            viewport=viewport,
            full=(axis_type == "full"),
        )
        self.status_changed.emit()

    # ==================================================
    def set_cell(self, mode=None):
        """
        Set unit cell.

        Args:
            mode (str, optional): mode "single/all/off.

        Note:
            - if mode is None, default is used.
        """
        if mode is None:
            mode = self._status["cell_mode"]
        else:
            self._status["cell_mode"] = mode

        if mode == "off":
            self.remove_actor("unit_cell")
        elif mode == "single":
            self.show_cell([0, 0, 0], [1, 1, 1])
        else:
            self.show_cell()
        self.set_axis()
        self.status_changed.emit()

    # ==================================================
    # internal use (general).
    # ==================================================
    def init_data_model(self):
        """
        Initialize data model.

        :meta private:
        """
        self._selected_actor = {}  # actor selection, {actor_name: property}.

        self._actor_object_type = {}  # from actor_name to (object_type).
        self._data = {}
        for object_type, value in object_default.items():
            self._data[object_type] = GroupModel(self, object_type, value)
            self._data[object_type].batch = self._batch_render  # a change of a group renders once.

    # ==================================================
    def set_theme(self, theme=None):
        """
        Set pyvista theme.

        Args:
            theme (str): pyvista theme, "document/dark/paraview".

        :meta private:
        """
        if theme is None:
            theme = detail["theme"]
        pv.set_plot_theme(theme)
        pv.global_theme.transparent_background = True
        pv.global_theme.axes.show = False
        pv.global_theme.axes.box = False
        pv.global_theme.cmap = "bwr"
        pv.global_theme.show_scalar_bar = False
        pv.global_theme.allow_empty_mesh = True

    # ==================================================
    def show_cell(self, lower=None, dimensions=None):
        """
        Show unit cell.

        Args:
            lower (list, optional): lower bound indices, [int].
            dimensions (list, optional): repeat times, [int].

        Note:
            - if lower/dimensions is None, default is used.

        :meta private:
        """
        origin = self.origin
        if lower is None:
            lower = self._status["plus"]["ilower"]
        if dimensions is None:
            dimensions = self._status["plus"]["dims"]
        cell = create_unit_cell(self.A_matrix, origin, lower, dimensions)

        self.add_mesh(
            cell,
            line_width=self._preference["cell"]["line_width"],
            color=all_colors[self._preference["cell"]["color"]][0],  # hex,
            opacity=self._preference["cell"]["opacity"],
            smooth_shading=detail["smooth_shading"],
            name="unit_cell",
            pickable=False,
        )

    # ==================================================
    def set_light(self, light_type=None, color=None, intensity=None):
        """
        Set light.

        Args:
            light_type (str, optional): light type, "lightkit/3 lights/ver1".
            color (str, optional): light color.
            intensity (float, optional): intensity of light.

        Note:
            - if light_type/color/intensity is None, default is used.

        :meta private:
        """
        preference = self._preference["light"]
        if light_type is None:
            light_type = preference["type"]
        else:
            preference["type"] = light_type
        if color is None:
            color = preference["color"]
        else:
            preference["color"] = color
        if intensity is None:
            intensity = preference["intensity"]
        else:
            preference["intensity"] = intensity

        color = all_colors[color][1]

        def set_light_prop(color, lights):
            for light in lights:
                light.specular_color = color
                light.diffuse_color = color
                light.ambient_color = all_colors["black"][1]

        if light_type == "lightkit":
            self.remove_all_lights()
            self.enable_lightkit()
            lights = self.renderer.lights
            set_light_prop(color, lights)
            for light in lights:
                light.intensity = light.intensity + 0.2 * (intensity - 0.5) + 0.1
        elif light_type == "3 lights":
            self.remove_all_lights()
            self.enable_3_lights()
            lights = self.renderer.lights
            set_light_prop(color, lights)
            for light in lights[1:]:
                light.intensity = light.intensity + 0.4 * (intensity - 0.5)
        elif light_type == "ver1":
            self.remove_all_lights()
            self.add_light(pv.Light(light_type="headlight", intensity=0.55))
            self.add_light(pv.Light(light_type="headlight", intensity=intensity))

        if preference["pbr"]:
            self.add_light(pv.Light(color=color, light_type="headlight", intensity=1.0))

    # ==================================================
    def set_latex(self):
        """
        Set LaTeX environment.

        :meta private:
        """
        pass

    # ==================================================
    def screen_off(self):
        """
        Screen off.
        """
        if not self._off_screen:
            self.ren_win.SetOffScreenRendering(1)

    # ==================================================
    def screen_on(self):
        """
        Screen on.
        """
        if not self._off_screen:
            self.ren_win.SetOffScreenRendering(0)

    # ==================================================
    def clear_data(self):
        """
        Clear Data.
        """
        self._tab_group_view.close()
        self._clear_rows()
        self.data_removed.emit()

    # ==================================================
    def _clear_rows(self):
        """
        Clear all rows (isosurface data is kept).

        :meta private:
        """
        self.deselect_actor_all()
        self._remove_object_actors()
        self._block_remove_isosurface = True
        self._block_remove_actor = True  # already removed.
        try:
            for model in self._data.values():
                model.clear_data()
        finally:
            self._block_remove_isosurface = False
            self._block_remove_actor = False

    # ==================================================
    def _remove_object_actors(self):
        """
        Remove actors of all objects and their labels at once.

        Note:
            - removing actors one by one by name reads the dict of all actors each time.
            - as remove_actor(name), actors named "name-..." are also removed.

        :meta private:
        """
        names = set()
        for model in self._data.values():
            for row in model.tolist():
                names.update({row[COLUMN_NAME_ACTOR], row[COLUMN_LABEL_ACTOR]} - {""})
        if not names:
            return

        def is_object(key):
            return key in names or any(key[:i] in names for i, c in enumerate(key) if c == "-")

        actors = [actor for key, actor in self.renderer.actors.items() if is_object(key)]
        self.renderer.remove_actor(actors, reset_camera=False, render=False)
        for name in names:
            self._actor_object_type.pop(name, None)

    # ==================================================
    def get_camera_info(self):
        """
        Get camera info.

        Returns:
            - (dict) -- camera info.

        :meta private:
        """
        camera = self.camera
        dic = {
            "position": list(camera.position),
            "focal_point": list(camera.focal_point),
            "viewup": list(camera.up),
            "angle": camera.view_angle,
            "scale": camera.parallel_scale,
            "clipping_range": list(camera.clipping_range),
        }

        return dic

    # ==================================================
    def set_camera_info(self, info):
        """
        Get camera info.

        Args:
            info (dict): camera info.

        :meta private:
        """
        self.set_parallel_projection()
        self.camera.position = info["position"]
        self.camera.focal_point = info["focal_point"]
        self.camera.up = info["viewup"]
        if self._status["parallel_projection"]:
            self.camera.parallel_scale = info["scale"]
        else:
            self.camera.view_angle = info["angle"]
        self.camera.clipping_range = info["clipping_range"]

    # ==================================================
    def _set_default_zoom(self):
        """
        Set default zoom.

        :meta private:
        """
        view_vec = self.camera.direction
        self.view_vector(view_vec)
        self.reset_camera()
        self.render()

    # ==================================================
    # internal use (access data).
    # ==================================================
    @_batched
    def add_data(self, data):
        """
        Add data.

        Args:
            data (dict): all object data, {object_type: [[data]]}.

        :meta private:
        """
        if sum(len(i) for i in data.values()) == 0:
            return

        for object_type, model in data.items():
            model = [list(row) for row in model]
            n = self._data[object_type].columnCount()
            for row in model:  # actor names belong to the widget that drew them, and new ones are given by counters.
                if len(row) == n:  # others are skipped by the model.
                    row[COLUMN_NAME_ACTOR] = ""
                    row[COLUMN_LABEL_ACTOR] = ""
            self._data[object_type].set_data(model)

    # ==================================================
    @_batched
    def repeat_data(self):
        """
        Repeat data.

        :meta private:
        """
        data = self.get_data_dict(home_cell=True)
        if self._status["repeat"]:
            grid = create_cell_grid(self._status["plus"]["ilower"], self._status["plus"]["dims"])
            for object_type, model in data.items():
                n = len(model)
                if object_type != "text2d" and n > 0:
                    model = np.tile(np.array(model, dtype=object), (len(grid), 1))
                    for i, g in enumerate(grid):
                        model[n * i : n * (i + 1), COLUMN_CELL] = str(g)
                    data[object_type] = model.tolist()

        self.clear_data()
        self.add_data(data)
        self.set_clip()

    # ==================================================
    def set_nonrepeat(self):
        """
        Transform data to non-repeat data.
        """
        self.nonrepeat_data()
        self.document_changed.emit()

    # ==================================================
    @_batched
    def nonrepeat_data(self):
        """
        Transform data to non-repeat data.

        :meta private:
        """
        data = self.get_data_dict()
        for object_type, model in data.items():
            n = len(model)
            if object_type not in ["text2d", "caption"] and n > 0:
                model = np.array(model, dtype=object)
                pos = np.array([_parse_vector(i) for i in model[:, COLUMN_POSITION]])
                cell = np.array([_parse_vector(i, as_int=True) for i in model[:, COLUMN_CELL]])
                pos += cell
                pos = np.array(list(map(str, pos.tolist())), dtype=object)
                model[:, COLUMN_POSITION] = pos
                model[:, COLUMN_CELL] = "[0,0,0]"
                data[object_type] = model.tolist()

        self.clear_data()
        self.add_data(data)
        self.set_clip()
        self.write_info("* repeated objects converted to those of the home cell.")

    # ==================================================
    def set_actor(self, object_type, index, actor_name, column=COLUMN_NAME_ACTOR):
        """
        Set actor.

        Args:
            object_type (str): object type.
            index (QModelIndex): index.
            actor_name (str): actor name.
            column (int, optional): column.

        :meta private:
        """
        model = self._data[object_type]
        model.set_row_data(index, column, actor_name)
        if column == COLUMN_NAME_ACTOR:
            self._actor_object_type[actor_name] = object_type

        # set saved property.
        if actor_name in self._selected_actor.keys():
            actor = self.actors[actor_name]
            self._selected_actor[actor_name] = (actor.prop.show_edges, actor.prop.edge_color)

    # ==================================================
    def delete_actor(self, actor_name):
        """
        Remove actor.

        Args:
            actor_name (str): actor name.

        :meta private:
        """
        if actor_name != "":
            self.remove_actor(actor_name)
            if actor_name in self._actor_object_type.keys():
                del self._actor_object_type[actor_name]

    # ==================================================
    def change_check_state(self, object_type, row_data, index):
        """
        Change check state (when name is off, label is also off).

        Args:
            object_type (str): object type.
            row_data (list): row data.
            index (QModelIndex): index.

        :meta private:
        """
        UNCHECK = 0  # Qt.Uncheck.
        if object_type not in ["caption", "text2d"] and index.column() == 0:
            state = index.data(Qt.CheckStateRole)
            if state == UNCHECK:
                self._data[object_type].set_check(index, COLUMN_LABEL, UNCHECK)
        self.plot_data(object_type, row_data, index)

    # ==================================================
    # internal use (gui interface).
    # ==================================================
    def open_tab_group_view(self):
        """
        Open tab group view.

        :meta private:
        """
        self._tab_group_view.show()

    # ==================================================
    def release_mouse(self):
        """
        Release mouse button.

        :meta private:
        """
        pos = QCursor().pos()
        event = QMouseEvent(
            QEvent.MouseButtonRelease,
            pos,
            pos,
            Qt.LeftButton,
            Qt.LeftButton,
            Qt.NoModifier,
        )
        QCoreApplication.sendEvent(self, event)

    # ==================================================
    def keyPressEvent(self, event):
        """
        In order to prevent default keys.

        :meta private:
        """
        prevent_keys = detail["prevent_key"]
        if event.text() not in prevent_keys:
            super().keyPressEvent(event)
        else:
            pass

    # ==================================================
    def closeEvent(self, event):
        """
        In order to close QInteractor, and opened dialogs.

        :meta private:
        """
        if self._close_done:
            return
        self._close_done = True

        # delete the data table and the VTK widget itself, otherwise they remain and slow down new windows. the
        # VTK widget is not freed by the garbage collector: its signals are connected to lambdas holding it, a
        # reference cycle through Qt. kept, each closed widget used memory for the rest of the process, which
        # exhausted the memory of the Linux CI runner (Mesa renders in software). deleting it needs pyvistaqt >= 0.13.2:
        # before, the wrapper of its deleted GL surface stayed, and was returned for a new object at the same address.
        # scheduled first, so that a failing step below cannot skip it; deleted by Qt in the main thread.
        self._tab_group_view.deleteLater()
        self.deleteLater()

        # finish closing even if a step fails; the error is raised afterwards.
        try:
            try:
                self._mathjax.close()
            finally:
                self._tab_group_view.close()
        finally:
            super().close()

    # ==================================================
    def remove_data(self, object_type, row_data, index):
        """
        Remove data.

        Args:
            object_type (str): object type.
            row_data (list): row data.
            index (QIndexModel): index.

        :meta private:
        """
        if not self._block_remove_actor:
            actor_name = row_data[COLUMN_NAME_ACTOR]
            self.delete_actor(actor_name)

            if object_type not in ["caption", "text2d"]:
                actor_name = row_data[COLUMN_LABEL_ACTOR]
                self.delete_actor(actor_name)

        if object_type == "isosurface" and not self._block_remove_isosurface:
            filename = row_data[COLUMN_ISOSURFACE_FILE]
            # the removed row is still in the model here.
            n_used = sum(row[COLUMN_ISOSURFACE_FILE] == filename for row in self._data["isosurface"].tolist())
            if filename in self._isosurface_data.keys() and n_used <= 1:
                del self._isosurface_data[filename]
                self._isosurface_in_memory.discard(filename)

    # ==================================================
    # internal use (context menu).
    # ==================================================
    def show_context_menu(self, actor):
        """
        Show context menu.

        Args:
            actor (pv.Actor): picked actor.

        Note:
            - connect to open_selected, hide_selected, remove_selected signals are required.

        :meta private:
        """
        self.select_actor(actor.name)

        menu = QMenu(self.window())

        # open menu.
        opn = menu.addAction("Open")
        opn.triggered.connect(lambda: self.open_action(actor))

        # hide menu. default hiding actor is called at the end.
        hide = menu.addAction("Hide")
        hide.triggered.connect(lambda: self.hide_action(actor))

        # remove menu. default removing actor is called at the end.
        remove = menu.addAction("Remove")
        remove.triggered.connect(lambda: self.remove_action(actor))

        # should release mouse, and show context menu.
        self.release_mouse()
        menu.exec(QCursor().pos())

        # restore actor property.
        self.deselect_actor(actor.name)

    # ==================================================
    def open_action(self, actor):
        """
        Action for open in context menum.

        Args:
            actor (pv.Actor): actor.

        :meta private:
        """
        object_type, index = self.find_index(actor)
        self.open_tab_group_view()
        self._tab_group_view.select_tab(object_type)
        self._tab_group_view.view[object_type].select_row(index)

    # ==================================================
    def hide_action(self, actor):
        """
        Action for hide in context menu.

        Args:
            actor (pv.Actor): actor.

        :meta private:
        """
        object_type, index = self.find_index(actor)
        UNCHECK = 0  # Qt.Uncheck.
        self._data[object_type].setData(index, UNCHECK, Qt.CheckStateRole)

    # ==================================================
    def remove_action(self, actor):
        """
        Action for remove in context menu.

        Args:
            actor (pv.Actor): actor.

        :meta private:
        """
        object_type, index = self.find_index(actor)
        self._data[object_type].remove_row(index)
        self.deselect_actor_all()

    # ==================================================
    def select_actor(self, actor_name):
        """
        Select actor with spotlight.

        Args:
            actor_name (str): actor name.

        :meta private:
        """
        # already selected.
        if actor_name in self._selected_actor.keys():
            return

        actor = self.actors[actor_name]

        # save actor's diffuse color setting.
        prop = (actor.prop.show_edges, actor.prop.edge_color)
        self._selected_actor[actor_name] = prop

        # set selected.
        color = all_colors[detail["spotlight_color"]][0]  # hex
        actor.prop.show_edges = True
        actor.prop.edge_color = color

    # ==================================================
    def deselect_actor(self, actor_name):
        """
        Deselect actor with reset of spotlight.

        Args:
            actor_name (str): actor name.

        :meta private:
        """
        if actor_name in self.actors.keys() and actor_name in self._selected_actor.keys():
            actor = self.actors[actor_name]
            prop = self._selected_actor[actor_name]
            actor.prop.show_edges = prop[0]
            actor.prop.edge_color = prop[1]
            del self._selected_actor[actor_name]

    # ==================================================
    def deselect_actor_all(self):
        """
        Deselect all selected actors.

        :meta private:
        """
        actors = self.actors  # dict of all actors is created for each access.
        for actor_name, prop in self._selected_actor.items():
            if actor_name in actors:
                actor = actors[actor_name]
                actor.prop.show_edges = prop[0]
                actor.prop.edge_color = prop[1]
        self._selected_actor = {}

    # ==================================================
    def change_selection(self, object_type, deselect, select):
        """
        Change selection for spotlight.

        Args:
            object_type (str): object type.
            deselect (list): deselected rows.
            select (list): selected rows.

        :meta private:
        """
        # skip for caption and text2d.
        if object_type in ["caption", "text2d"]:
            return

        # deselected.
        if deselect:
            for row in deselect:
                actor_name = row[COLUMN_NAME_ACTOR]
                self.deselect_actor(actor_name)

        # selected.
        if select:
            for row in select:
                actor_name = row[COLUMN_NAME_ACTOR]
                if actor_name != "":
                    self.select_actor(actor_name)

    # ==================================================
    def find_index(self, actor):
        """
        Find index from actor.

        Args:
            actor (pv.Actor): actor.
            label (bool, optional): label actor ?

        Returns:
            - (str) -- object type.
            - (QModelIndex) -- index.

        :meta private:
        """
        actor_name = actor.name
        object_type = self._actor_object_type[actor_name]
        index = self._data[object_type].find_item(actor_name, COLUMN_NAME_ACTOR)
        assert len(index) < 3
        # when parent=child[0], take child one.
        index = index[-1].index().siblingAtColumn(0)
        return object_type, index

    # ==================================================
    # internal use (add object utility).
    # ==================================================
    def set_common_row_data(self, object_type, opacity, position, cell, name, label, margin, show=None, show_label=None):
        """
        Set common row data.

        Args:
            object_type (str): object type.
            opacity (float): opacity.
            position (str): position.
            cell (str): cell.
            name (str): group name.
            label (str): label.
            margin (int): label margin.
            show (bool, optional): show the object ?
            show_label (bool, optional): show the label ?

        Returns:
            - (dict) -- row data.

        :meta private:
        """
        data = self._data[object_type].column_default
        header = self._data[object_type].header
        row_data = dict(zip(header, data))

        if opacity is not None:
            row_data["opacity"] = convert_to_str(opacity)
        if position is not None:
            if isinstance(position, np.ndarray):
                position = position.tolist()
            row_data["position"] = convert_to_str(position)
        if cell is not None:
            if isinstance(cell, np.ndarray):
                cell = cell.tolist()
            row_data["cell"] = convert_to_str(cell)
        if name is not None:
            row_data["name"] = name
        if label is not None:
            row_data["label"] = label
            row_data["label_check"] = self._preference["label"]["default_check"]
        if margin is not None:
            row_data["margin"] = convert_to_str(margin)
        if show is not None:
            row_data["name_check"] = bool(show)
        if show_label is not None:
            row_data["label_check"] = bool(show_label)

        return row_data

    # ==================================================
    # internal use (plot object utility).
    # ==================================================
    def plot_data(self, object_type, row_data, index):
        """
        Plot mesh from data.

        Args:
            object_type (str): object type.
            row_data (list): row data.
            index (QIndexModel): index.

        :meta private:
        """
        tag = self._data[object_type].header
        no_label = object_type in ["caption", "text2d"]
        row_info = dict(zip(tag, row_data))
        name_check, label_check = self.check_hide(row_info, no_label)
        position = row_info["position"]
        cell = row_info["cell"]
        positionT = convert_str_vector(vector=position, cell=cell, A=self.A_matrix)
        if name_check:
            self._plot_signal[object_type].plot.emit(index, row_info, positionT)
        if label_check and not no_label:
            self.plot_label(object_type, index, row_info, positionT)

    # ==================================================
    @_batched
    def redraw(self):
        """
        Redraw all object.

        :meta private:
        """
        for model in self._data.values():
            model.emit_update_all()

    # ==================================================
    def common_option(self, actor, positionT, obj):
        """
        Create common option to plot.

        Args:
            actor (str): actor name.
            positionT (numpy.ndarray): position (transformed).
            obj (vtk.PolyData): object to plot.

        Returns:
            - (dict) -- common option.

        :meta private:
        """
        new = actor == ""
        if new:  # not the default name by the mesh address, which can be reused after the mesh is freed.
            actor = f"Object(Counter={self._object_counter})"
            self._object_counter += 1

        g = obj.copy()
        g = g.translate(positionT, inplace=True)

        option = {
            "mesh": g,
            "smooth_shading": detail["smooth_shading"],
            "pbr": self._preference["light"]["pbr"],
            "metallic": self._preference["light"]["metallic"],
            "roughness": self._preference["light"]["roughness"],
            "name": actor,
            "show_edges": False,
        }
        if REMOVE_EXISTING_ACTOR:
            option["remove_existing_actor"] = not new  # a new name has no actor to remove: no search through all actors.

        return option

    # ==================================================
    def label_option(self, positionT, label, margin):
        """
        Create common option to plot.

        Args:
            positionT (numpy.ndarray): position (transformed).
            label (str): label.
            margin (int): margin.

        Returns:
            - (dict) -- label option.

        :meta private:
        """
        option = {
            "points": positionT,
            "labels": [" " * int(margin) + label],
            "font_family": self._preference["label"]["font"],
            "font_size": self._preference["label"]["size"],
            "bold": self._preference["label"]["bold"],
            "italic": self._preference["label"]["italic"],
            "text_color": all_colors[self._preference["label"]["color"]][0],
            "shape": None,
            "show_points": False,
            "always_visible": True,
        }

        return option

    # ==================================================
    def check_hide(self, row_data, no_label=False):
        """
        Check hide state.

        Args:
            row_data (list): data in a row, [str].
            no_label (bool, optional): without label data ?

        Returns:
            - (bool) -- display name ?
            - (bool) -- display label ?

        :meta private:
        """
        name_check = row_data["name_check"]
        if not no_label:
            if name_check:
                label_check = row_data["label_check"]
            else:
                label_check = False
        else:
            label_check = True

        # hide existing actors (new rows have no actor yet).
        hide = []
        if not label_check and row_data["label_actor"]:
            hide.append(row_data["label_actor"])
        if not name_check and row_data["name_actor"]:
            hide.append(row_data["name_actor"])
        if hide:
            actors = self.actors  # dict of all actors is created for each access.
            for name in hide:
                if name in actors:
                    actors[name].SetVisibility(False)

        return name_check, label_check

    # ==================================================
    # internal use (plot each object).
    # ==================================================
    def plot_data_site(self, index, data, positionT):
        """
        Plot site.

        Args:
            index (QModelIndex): index.
            data (dict): data list.
            positionT (numpy.ndarray): position (transformed).

        :meta private:
        """
        actor = data["name_actor"]
        size = float(data["size"])
        color = all_colors[data["color"]][0]  # hex
        opacity = float(data["opacity"])

        obj = _site_sphere(size)  # copied in common_option.
        option_add = {"color": color, "opacity": opacity}

        option = self.common_option(actor=actor, positionT=positionT, obj=obj)
        option = option | option_add

        actor = self.add_mesh(**option)
        self.set_actor("site", index, actor.name)
        self.clip_actor(data["position"], data["cell"], actor.name, data["label_actor"])

    # ==================================================
    def _not_drawn(self, object_type, index, data, reason):
        """
        Tell that an object is not drawn, and remove the object drawn before an edit.

        Args:
            object_type (str): object type.
            index (QModelIndex): index.
            data (dict): data list.
            reason (str): reason.

        :meta private:
        """
        self.write_info(f"* {object_type} '{data['name']}' is not drawn: {reason}.")
        actor = data["name_actor"]
        if actor != "":
            self.delete_actor(actor)
            self._data[object_type].set_row_data(index, COLUMN_NAME_ACTOR, "")

    # ==================================================
    def _tips_left_out(self, object_type, data, left_out):
        """
        Tell that arrow tips of an object are not drawn.

        Args:
            object_type (str): object type.
            data (dict): data list.
            left_out (list): "arrow1" and "arrow2" of tips left out.

        :meta private:
        """
        if left_out:
            tips = " and ".join(left_out)
            reason = "the tip has" if len(left_out) == 1 else "the tips have"
            self.write_info(f"* {object_type} '{data['name']}' is drawn without {tips}: {reason} no length or direction.")

    # ==================================================
    def plot_data_bond(self, index, data, positionT):
        """
        Plot bond.

        Args:
            index (QModelIndex): index.
            data (dict): data list.
            positionT (numpy.ndarray): position (transformed).

        :meta private:
        """
        actor = data["name_actor"]
        direction = data["direction"]
        width = float(data["width"])
        color = data["color"]
        color2 = data["color2"]
        transform = not data["cartesian_check"]
        opacity = float(data["opacity"])

        directionT = convert_str_vector(vector=direction, transform=transform, A=self.A_matrix)
        if np.linalg.norm(directionT) == 0.0:  # a cylinder needs a direction.
            self._not_drawn("bond", index, data, "its length is 0")
            return

        if color2 != color:
            obj = create_bond(direction=directionT, width=width, twotone=True)
            cmap = custom_colormap([color, color2])
            option_add = {"show_scalar_bar": False, "cmap": cmap, "opacity": opacity}
        else:
            obj = create_bond(direction=directionT, width=width, twotone=False)
            option_add = {"color": all_colors[color][0], "opacity": opacity}

        option = self.common_option(actor=actor, positionT=positionT, obj=obj)
        option = option | option_add

        actor = self.add_mesh(**option)
        self.set_actor("bond", index, actor.name)
        self.clip_actor(data["position"], data["cell"], actor.name, data["label_actor"])

    # ==================================================
    def plot_data_vector(self, index, data, positionT):
        """
        Plot vector.

        Args:
            index (QModelIndex): index.
            data (dict): data list.
            positionT (numpy.ndarray): position (transformed).

        :meta private:
        """
        actor = data["name_actor"]
        direction = data["direction"]
        length = float(data["length"])
        width = float(data["width"])
        offset = float(data["offset"])
        color = all_colors[data["color"]][0]  # hex
        transform = not data["cartesian_check"]
        shaft_radius = float(data["shaft R"])
        tip_radius = float(data["tip R"])
        tip_length = float(data["tip length"])
        opacity = float(data["opacity"])

        directionT = convert_str_vector(vector=direction, transform=transform, A=self.A_matrix)
        norm = float(np.linalg.norm(directionT))
        drawn_length = abs(length) * norm if length < CHOP else length  # as create_vector() uses it.
        if norm == 0.0 or drawn_length < CHOP:  # an arrow of length 0 cannot be made (the direction is normalized).
            self.write_info(f"* vector '{data['name']}' is not drawn: its length is 0.")
            if actor != "":  # remove the vector drawn before an edit.
                self.delete_actor(actor)
                self._data["vector"].set_row_data(index, COLUMN_NAME_ACTOR, "")
            return

        obj = create_vector(
            direction=directionT,
            length=length,
            width=width,
            offset=offset,
            shaft_radius=shaft_radius,
            tip_radius=tip_radius,
            tip_length=tip_length,
        )
        option_add = {"color": color, "opacity": opacity}

        option = self.common_option(actor=actor, positionT=positionT, obj=obj)
        option = option | option_add

        actor = self.add_mesh(**option)
        self.set_actor("vector", index, actor.name)
        self.clip_actor(data["position"], data["cell"], actor.name, data["label_actor"])

    # ==================================================
    def plot_data_orbital(self, index, data, positionT):
        """
        Plot orbital.

        Args:
            index (QModelIndex): index.
            data (dict): data list.
            positionT (numpy.ndarray): position (transformed).

        :meta private:
        """
        actor = data["name_actor"]
        shape = data["shape"]
        surface = data["surface"]
        size = float(data["size"])
        theta_phi_range = _parse_vector(data["range"]).tolist()  # also expressions, as the table accepts.
        color = data["color"]
        opacity = float(data["opacity"])

        obj = create_orbital(shape=shape, surface=surface, size=size, theta_phi_range=theta_phi_range)
        if check_color(color):
            option_add = {"color": all_colors[color][0], "opacity": opacity}
        else:
            scalars = "surface"
            if scalars in obj.array_names:
                clim = get_data_range(obj[scalars])
                option_add = {
                    "cmap": color.strip("*"),
                    "scalars": scalars,
                    "clim": clim,
                    "opacity": opacity,
                    "show_scalar_bar": False,
                }
            else:
                option_add = {
                    "cmap": color.strip("*"),
                    "opacity": opacity,
                    "show_scalar_bar": False,
                }

        option = self.common_option(actor=actor, positionT=positionT, obj=obj)
        option = option | option_add

        actor = self.add_mesh(**option)
        self.set_actor("orbital", index, actor.name)
        self.clip_actor(data["position"], data["cell"], actor.name, data["label_actor"])

    # ==================================================
    def plot_data_stream(self, index, data, positionT):
        """
        Plot stream (vectors in cartesian coordinate).

        Args:
            index (QModelIndex): index.
            data (dict): data list.
            positionT (numpy.ndarray): position (transformed).

        :meta private:
        """
        component_str = {"abs": None, "x": 0, "y": 1, "z": 2}

        actor = data["name_actor"]
        shape = data["shape"]
        vector = data["vector"]
        size = float(data["size"])
        theta_phi_range = _parse_vector(data["range"]).tolist()  # also expressions, as the table accepts.
        division = _parse_vector(data["division"], as_int=True).tolist()
        length = float(data["length"])
        width = float(data["width"])
        offset = float(data["offset"])
        abs_scale = data["abs_scale_check"]
        color = data["color"]
        component = component_str[data["component"]]
        shaft_radius = float(data["shaft R"])
        tip_radius = float(data["tip R"])
        tip_length = float(data["tip length"])
        opacity = float(data["opacity"])

        if arrow_length([1.0, 0.0, 0.0], length) == 0.0:  # an arrow of length 0 cannot be made (a short one is scaled).
            self._not_drawn("stream", index, data, "its length is 0")
            return

        obj = create_stream(
            shape=shape,
            vector=vector,
            size=size,
            theta_phi_range=theta_phi_range,
            division=division,
            length=length,
            width=width,
            offset=offset,
            abs_scale=abs_scale,
            shaft_radius=shaft_radius,
            tip_radius=tip_radius,
            tip_length=tip_length,
        )
        if obj is None:
            self._not_drawn("stream", index, data, "all its arrows have length 0")
            return

        if check_color(color):
            option_add = {
                "color": all_colors[color][0],
                "opacity": opacity,
            }
        else:
            scalars = "GlyphVector"
            if scalars in obj.array_names:
                clim = get_data_range(obj[scalars])
                option_add = {
                    "clim": clim,
                    "scalars": scalars,
                    "cmap": color.strip("*"),
                    "show_scalar_bar": False,
                    "component": component,
                    "opacity": opacity,
                }
            else:
                option_add = {
                    "cmap": color.strip("*"),
                    "show_scalar_bar": False,
                    "opacity": opacity,
                }

        option = self.common_option(actor=actor, positionT=positionT, obj=obj)
        option = option | option_add

        actor = self.add_mesh(**option)
        self.set_actor("stream", index, actor.name)
        self.clip_actor(data["position"], data["cell"], actor.name, data["label_actor"])

    # ==================================================
    def plot_data_line(self, index, data, positionT):
        """
        Plot line.

        Args:
            index (QModelIndex): index.
            data (dict): data list.
            positionT (numpy.ndarray): position (transformed).

        :meta private:
        """
        actor = data["name_actor"]
        direction = data["direction"]
        width = float(data["width"])
        arrow1 = data["arrow1_check"]
        arrow2 = data["arrow2_check"]
        tip_radius = float(data["tip R"])
        tip_length = float(data["tip length"])
        color = all_colors[data["color"]][0]
        transform = not data["cartesian_check"]
        opacity = float(data["opacity"])

        directionT = convert_str_vector(vector=direction, transform=transform, A=self.A_matrix)
        if np.linalg.norm(directionT) == 0.0:  # a cylinder needs a direction.
            self._not_drawn("line", index, data, "its length is 0")
            return

        left_out = []
        obj = create_line(
            direction=directionT,
            width=width,
            arrow1=arrow1,
            arrow2=arrow2,
            tip_radius=tip_radius,
            tip_length=tip_length,
            left_out=left_out,
        )
        self._tips_left_out("line", data, left_out)
        option_add = {"color": color, "opacity": opacity}

        option = self.common_option(actor=actor, positionT=positionT, obj=obj)
        option = option | option_add

        actor = self.add_mesh(**option)
        self.set_actor("line", index, actor.name)
        self.clip_actor(data["position"], data["cell"], actor.name, data["label_actor"])

    # ==================================================
    def plot_data_plane(self, index, data, positionT):
        """
        Plot plane.

        Args:
            index (QModelIndex): index.
            data (dict): data list.
            positionT (numpy.ndarray): position (transformed).

        :meta private:
        """
        actor = data["name_actor"]
        normal = data["normal"]
        x_size = float(data["x_size"])
        y_size = float(data["y_size"])
        color = all_colors[data["color"]][0]  # hex
        width = float(data["width"])
        grid = data["grid_check"]
        grid_color = all_colors[data["grid_color"]][0]  # hex
        transform = not data["cartesian_check"]
        opacity = float(data["opacity"])

        normalT = convert_str_vector(vector=normal, transform=transform, A=self.A_matrix)
        if np.linalg.norm(normalT) == 0.0:  # the object needs a direction.
            self._not_drawn("plane", index, data, "its normal is 0")
            return

        obj = create_plane(normal=normalT, x_size=x_size, y_size=y_size)
        option_add = {
            "color": color,
            "opacity": opacity,
            "show_edges": grid,
            "line_width": width,
            "edge_color": grid_color,
        }

        option = self.common_option(actor=actor, positionT=positionT, obj=obj)
        option = option | option_add

        actor = self.add_mesh(**option)
        self.set_actor("plane", index, actor.name)
        self.clip_actor(data["position"], data["cell"], actor.name, data["label_actor"])

    # ==================================================
    def plot_data_circle(self, index, data, positionT):
        """
        Plot circle.

        Args:
            index (QModelIndex): index.
            data (dict): data list.
            positionT (numpy.ndarray): position (transformed).

        :meta private:
        """
        actor = data["name_actor"]
        normal = data["normal"]
        size = float(data["size"])
        color = all_colors[data["color"]][0]  # hex
        width = float(data["width"])
        edge = data["edge_check"]
        edge_color = all_colors[data["edge_color"]][0]  # hex
        transform = not data["cartesian_check"]
        opacity = float(data["opacity"])

        normalT = convert_str_vector(vector=normal, transform=transform, A=self.A_matrix)
        if np.linalg.norm(normalT) == 0.0:  # the object needs a direction.
            self._not_drawn("circle", index, data, "its normal is 0")
            return

        obj = create_circle(normal=normalT, size=size)
        option_add = {
            "color": color,
            "opacity": opacity,
            "show_edges": edge,
            "line_width": width,
            "edge_color": edge_color,
        }

        option = self.common_option(actor=actor, positionT=positionT, obj=obj)
        option = option | option_add

        actor = self.add_mesh(**option)
        self.set_actor("circle", index, actor.name)
        self.clip_actor(data["position"], data["cell"], actor.name, data["label_actor"])

    # ==================================================
    def plot_data_torus(self, index, data, positionT):
        """
        Plot torus.

        Args:
            index (QModelIndex): index.
            data (dict): data list.
            positionT (numpy.ndarray): position (transformed).

        :meta private:
        """
        actor = data["name_actor"]
        normal = data["normal"]
        size = float(data["size"])
        color = all_colors[data["color"]][0]  # hex
        width = float(data["width"])
        transform = not data["cartesian_check"]
        opacity = float(data["opacity"])

        normalT = convert_str_vector(vector=normal, transform=transform, A=self.A_matrix)
        if np.linalg.norm(normalT) == 0.0:  # the object needs a direction.
            self._not_drawn("torus", index, data, "its normal is 0")
            return

        obj = create_torus(normal=normalT, size=size, width=width)
        option_add = {"color": color, "opacity": opacity}

        option = self.common_option(actor=actor, positionT=positionT, obj=obj)
        option = option | option_add

        actor = self.add_mesh(**option)
        self.set_actor("torus", index, actor.name)
        self.clip_actor(data["position"], data["cell"], actor.name, data["label_actor"])

    # ==================================================
    def plot_data_ellipsoid(self, index, data, positionT):
        """
        Plot ellipsoid.

        Args:
            index (QModelIndex): index.
            data (dict): data list.
            positionT (numpy.ndarray): position (transformed).

        :meta private:
        """
        actor = data["name_actor"]
        normal = data["normal"]
        x_size = float(data["x_size"])
        y_size = float(data["y_size"])
        z_size = float(data["z_size"])
        color = all_colors[data["color"]][0]  # hex
        transform = not data["cartesian_check"]
        opacity = float(data["opacity"])

        normalT = convert_str_vector(vector=normal, transform=transform, A=self.A_matrix)
        if np.linalg.norm(normalT) == 0.0:  # the object needs a direction.
            self._not_drawn("ellipsoid", index, data, "its normal is 0")
            return

        obj = create_ellipsoid(normal=normalT, x_size=x_size, y_size=y_size, z_size=z_size)
        option_add = {"color": color, "opacity": opacity}

        option = self.common_option(actor=actor, positionT=positionT, obj=obj)
        option = option | option_add

        actor = self.add_mesh(**option)
        self.set_actor("ellipsoid", index, actor.name)
        self.clip_actor(data["position"], data["cell"], actor.name, data["label_actor"])

    # ==================================================
    def plot_data_toroid(self, index, data, positionT):
        """
        Plot toroid.

        Args:
            index (QModelIndex): index.
            data (dict): data list.
            positionT (numpy.ndarray): position (transformed).

        :meta private:
        """
        actor = data["name_actor"]
        normal = data["normal"]
        size = float(data["size"])
        width = float(data["width"])
        x_scale = float(data["x_scale"])
        y_scale = float(data["y_scale"])
        z_scale = float(data["z_scale"])
        ring_shape = float(data["ring_shape"])
        tube_shape = float(data["tube_shape"])
        color = all_colors[data["color"]][0]  # hex
        transform = not data["cartesian_check"]
        opacity = float(data["opacity"])

        normalT = convert_str_vector(vector=normal, transform=transform, A=self.A_matrix)
        if np.linalg.norm(normalT) == 0.0:  # the object needs a direction.
            self._not_drawn("toroid", index, data, "its normal is 0")
            return

        obj = create_toroid(
            normal=normalT,
            size=size,
            width=width,
            x_scale=x_scale,
            y_scale=y_scale,
            z_scale=z_scale,
            ring_shape=ring_shape,
            tube_shape=tube_shape,
        )
        option_add = {"color": color, "opacity": opacity}

        option = self.common_option(actor=actor, positionT=positionT, obj=obj)
        option = option | option_add

        actor = self.add_mesh(**option)
        self.set_actor("toroid", index, actor.name)
        self.clip_actor(data["position"], data["cell"], actor.name, data["label_actor"])

    # ==================================================
    def plot_data_box(self, index, data, positionT):
        """
        Plot box.

        Args:
            index (QModelIndex): index.
            data (dict): data list.
            positionT (numpy.ndarray): position (transformed).

        :meta private:
        """
        actor = data["name_actor"]
        a1 = data["a1"]
        a2 = data["a2"]
        a3 = data["a3"]
        width = float(data["width"])
        edge = data["edge_check"]
        edge_color = all_colors[data["edge_color"]][0]  # hex
        wireframe = data["wireframe_check"]
        color = all_colors[data["color"]][0]  # hex
        transform = not data["cartesian_check"]
        opacity = float(data["opacity"])

        a1 = convert_str_vector(vector=a1, transform=transform, A=self.A_matrix)
        a2 = convert_str_vector(vector=a2, transform=transform, A=self.A_matrix)
        a3 = convert_str_vector(vector=a3, transform=transform, A=self.A_matrix)

        obj = create_box(a1=a1, a2=a2, a3=a3)
        if wireframe:
            option_add = {
                "color": color,
                "opacity": opacity,
                "style": "wireframe",
                "line_width": width,
            }
        else:
            option_add = {
                "color": color,
                "opacity": opacity,
                "show_edges": edge,
                "line_width": width,
                "edge_color": edge_color,
            }

        option = self.common_option(actor=actor, positionT=positionT, obj=obj)
        option = option | option_add

        actor = self.add_mesh(**option)
        self.set_actor("box", index, actor.name)
        self.clip_actor(data["position"], data["cell"], actor.name, data["label_actor"])

    # ==================================================
    def plot_data_polygon(self, index, data, positionT):
        """
        Plot polygon.

        Args:
            index (QModelIndex): index.
            data (dict): data list.
            positionT (numpy.ndarray): position (transformed).

        :meta private:
        """
        actor = data["name_actor"]
        point = data["point"]
        connectivity = data["connectivity"]
        width = float(data["width"])
        edge = data["edge_check"]
        edge_color = all_colors[data["edge_color"]][0]  # hex
        wireframe = data["wireframe_check"]
        color = all_colors[data["color"]][0]  # hex
        transform = not data["cartesian_check"]
        opacity = float(data["opacity"])

        pointT = convert_str_vector(vector=point, transform=transform, A=self.A_matrix)
        connectivity = [[int(x) for x in face] for face in str_to_sympy(connectivity)]  # faces may differ in size.

        obj = create_polygon(point=pointT, connectivity=connectivity)
        if wireframe:
            option_add = {
                "color": color,
                "opacity": opacity,
                "style": "wireframe",
                "line_width": width,
            }
        else:
            option_add = {
                "color": color,
                "opacity": opacity,
                "show_edges": edge,
                "line_width": width,
                "edge_color": edge_color,
            }

        option = self.common_option(actor=actor, positionT=positionT, obj=obj)
        option = option | option_add

        actor = self.add_mesh(**option)
        self.set_actor("polygon", index, actor.name)
        self.clip_actor(data["position"], data["cell"], actor.name, data["label_actor"])

    # ==================================================
    def plot_data_text3d(self, index, data, positionT):
        """
        Plot text3d (view and offset in reduced coordinate).

        Args:
            index (QModelIndex): index.
            data (dict): data list.
            positionT (numpy.ndarray): position (transformed).

        :meta private:
        """
        actor = data["name_actor"]
        text = data["text"]
        size = float(data["size"])
        view = data["view"]
        depth = float(data["depth"])
        offset = data["offset"]
        color = all_colors[data["color"]][0]  # hex
        opacity = float(data["opacity"])

        view = convert_str_vector(vector=view, transform=False)
        if np.linalg.norm(view) == 0.0:  # the text needs a direction to face.
            self._not_drawn("text3d", index, data, "its view direction is 0")
            return
        offset = convert_str_vector(vector=offset, transform=False)

        obj = create_text3d(
            text=text,
            size=size,
            view=view,
            depth=depth,
            offset=offset,
            A=self.A_matrix_norm,
        )
        option_add = {"color": color, "opacity": opacity}

        option = self.common_option(actor=actor, positionT=positionT, obj=obj)
        option = option | option_add

        actor = self.add_mesh(**option)
        self.set_actor("text3d", index, actor.name)
        self.clip_actor(data["position"], data["cell"], actor.name, data["label_actor"])

    # ==================================================
    def plot_data_isosurface(self, index, data, positionT):
        """
        Plot isosurface.

        Args:
            index (QModelIndex): index.
            data (dict): data list.
            positionT (numpy.ndarray): position (transformed).

        :meta private:
        """
        actor = data["name_actor"]
        data_name = data["data"]
        value = _parse_vector(data["value"]).tolist()  # also expressions, as the table accepts.
        surface = data["surface"]
        color = data["color"]
        color_range = _parse_vector(data["color_range"]).tolist()
        opacity = float(data["opacity"])

        if data_name == "":
            return
        elif self._isosurface_data.get(data_name) is None:
            data_name = self.set_isosurface_data(data_name)
        if data_name == "":
            return

        grid_data = self._isosurface_data[data_name]
        if surface not in (grid_data["surface"] or {}).keys():
            surface = ""

        obj = create_isosurface(grid_data, value, surface)
        if len(obj.point_data.keys()) < 1:
            return

        if check_color(color):
            option_add = {"color": all_colors[color][0], "opacity": opacity}
        elif surface == "":
            option_add = {
                "cmap": color.strip("*"),
                "opacity": opacity,
                "show_scalar_bar": False,
            }
        else:
            clim = color_range
            option_add = {
                "cmap": color.strip("*"),
                "clim": clim,
                "scalars": surface,
                "opacity": opacity,
                "show_scalar_bar": False,
            }

        option = self.common_option(actor=actor, positionT=positionT, obj=obj)
        option = option | option_add

        actor = self.add_mesh(**option)
        self.set_actor("isosurface", index, actor.name)
        self.clip_actor(data["position"], data["cell"], actor.name, data["label_actor"])

    # ==================================================
    def plot_data_spline(self, index, data, positionT):
        """
        Plot spline.

        Args:
            index (QModelIndex): index.
            data (dict): data list.
            positionT (numpy.ndarray): position (transformed).

        :meta private:
        """
        actor = data["name_actor"]
        point = data["point"]
        width = float(data["width"])
        n_interp = int(data["n_interp"])
        closed = data["closed_check"]
        natural = data["natural_check"]
        arrow1 = data["arrow1_check"]
        arrow2 = data["arrow2_check"]
        tip_radius = float(data["tip R"])
        tip_length = float(data["tip length"])
        color = all_colors[data["color"]][0]
        transform = not data["cartesian_check"]
        opacity = float(data["opacity"])

        pointT = convert_str_vector(vector=point, transform=transform, A=self.A_matrix)

        left_out = []
        obj = create_spline(
            point=pointT,
            width=width,
            n_interp=n_interp,
            closed=closed,
            natural=natural,
            arrow1=arrow1,
            arrow2=arrow2,
            tip_radius=tip_radius,
            tip_length=tip_length,
            left_out=left_out,
        )
        self._tips_left_out("spline", data, left_out)
        option_add = {"color": color, "opacity": opacity}

        option = self.common_option(actor=actor, positionT=positionT, obj=obj)
        option = option | option_add

        actor = self.add_mesh(**option)
        self.set_actor("spline", index, actor.name)
        self.clip_actor(data["position"], data["cell"], actor.name, data["label_actor"])

    # ==================================================
    def plot_data_spline_t(self, index, data, positionT):
        """
        Plot spline (parametric).

        Args:
            index (QModelIndex): index.
            data (dict): data list.
            positionT (numpy.ndarray): position (transformed).

        :meta private:
        """
        actor = data["name_actor"]
        point = data["point"]
        t_range = data["t_range"]
        width = float(data["width"])
        n_interp = int(data["n_interp"])
        closed = data["closed_check"]
        natural = data["natural_check"]
        arrow1 = data["arrow1_check"]
        arrow2 = data["arrow2_check"]
        tip_radius = float(data["tip R"])
        tip_length = float(data["tip length"])
        color = all_colors[data["color"]][0]
        transform = not data["cartesian_check"]
        opacity = float(data["opacity"])

        t_range = convert_str_vector(vector=t_range, transform=False)
        if t_range[2] == 0.0:  # the points of t would never end.
            self._not_drawn("spline_t", index, data, "its step of t is 0")
            return

        A = self.A_matrix if transform else np.eye(4)
        left_out = []
        obj = create_spline_t(
            point, t_range, width, n_interp, closed, natural, arrow1, arrow2, tip_radius, tip_length, A, left_out
        )
        self._tips_left_out("spline_t", data, left_out)
        option_add = {"color": color, "opacity": opacity}

        option = self.common_option(actor=actor, positionT=positionT, obj=obj)
        option = option | option_add

        actor = self.add_mesh(**option)
        self.set_actor("spline_t", index, actor.name)
        self.clip_actor(data["position"], data["cell"], actor.name, data["label_actor"])

    # ==================================================
    def plot_data_caption(self, index, data, positionT):
        """
        Plot caption.

        Args:
            index (QModelIndex): index.
            data (dict): data list.
            positionT (numpy.ndarray): position (transformed).

        :meta private:
        """
        actor = data["name_actor"]
        margin = int(data["margin"])
        caption = _caption_labels(data["caption"], positionT)
        if caption is None:  # e.g. from a file or a table edit.
            self.write_info(f"* caption '{data['name']}' is not drawn: one caption for each position is needed.")
            if actor != "":  # remove the caption drawn before the edit.
                self.delete_actor(actor)
                self._data["caption"].set_row_data(index, COLUMN_NAME_ACTOR, "")
            return
        size = int(data["size"])
        bold = data["bold_check"]
        color = all_colors[data["color"]][0]  # hex

        caption = [" " * margin + i for i in caption]

        option = {
            "points": positionT,
            "labels": caption,
            "font_size": size,
            "bold": bold,
            "text_color": color,
            "shape": None,
            "show_points": False,
            "always_visible": True,
        }

        if actor == "":
            actor = f"Actor2D(Counter={self._label_counter})"
            self._label_counter += 1

        actor = actor.replace("-labels", "")
        self.add_point_labels(name=actor, **option)
        self.set_actor("caption", index, actor + "-labels")
        # no implementation for clip_actor

    # ==================================================
    def plot_data_text2d(self, index, data, positionT):
        """
        Plot text 2d.

        Args:
            index (QModelIndex): index.
            data (dict): data list.
            positionT (numpy.ndarray): position (transformed).

        :meta private:
        """
        actor = data["name_actor"]
        position = data["position"]
        caption = data["caption"]
        size = int(data["size"])
        color = all_colors[data["color"]][0]
        font = data["font"]

        position = _parse_vector(position)[:2].tolist()  # as add_text2d() checks it, also with expressions.

        if actor == "":
            actor = f"Actor2D(Counter={self._label_counter})"
            self._label_counter += 1

        if "$" in caption:  # math.
            x, y = position
            ww, wh = self.window_size
            act = create_text2d(caption, self._mathjax, x * ww, y * wh, 5 * size, data["color"])
            self.add_actor(act, reset_camera=False, name=actor, pickable=False, render=True)
        else:
            option = {
                "position": position,
                "text": caption,
                "font_size": size,
                "color": color,
                "font": font,
                "viewport": True,
            }
            self.add_text(name=actor, **option)
        self.set_actor("text2d", index, actor)

    # ==================================================
    def plot_label(self, object_type, index, data, positionT):
        """
        Plot label.

        Args:
            object_type (str): object type.
            index (QModelIndex): index.
            data (dict): data list.
            positionT (numpy.ndarray): position (transformed).

        :meta private:
        """
        label = data["label"]
        actor = data["label_actor"]
        margin = int(data["margin"])

        option = self.label_option(positionT, label, margin)

        if actor == "":
            actor = f"Actor2D(Counter={self._label_counter})"
            self._label_counter += 1

        actor = actor.replace("-labels", "")
        self.add_point_labels(name=actor, **option)
        self.set_actor(object_type, index, actor + "-labels", COLUMN_LABEL_ACTOR)

    # ==================================================
    def document_dir(self):
        """
        Directory that data file names of the drawing are relative to.

        Returns:
            - (Path) -- directory of the drawing file, or the current directory if it was never loaded or saved.
        """
        return self._document_dir if self._document_dir is not None else Path.cwd()

    # ==================================================
    def set_isosurface_data(self, filename):
        """
        Set isosurface data.

        Args:
            filename (str): filename.

        Returns:
            - (str) -- valid file name.

        :meta private:
        """
        path_abs, path_rel, base, ext, folder = split_filename(filename, self.document_dir())
        if os.path.exists(path_abs):
            if type(filename) != tuple:
                if ext == ".xsf":
                    grid_data = extract_data_xsf(path_abs)
                else:
                    grid_data = read_dict(path_abs)

            fname = Path(path_rel).as_posix()  # the same name on all platforms.
            self._isosurface_data[fname] = grid_data
        else:
            fname = ""

        return fname

    # ==================================================
    def plot_orbital_from_data(
        self,
        name,
        shape,
        surface=None,
        size=1.0,
        point_size=0.03,
        spherical_plot=False,
        color="coolwarm",
        opacity=1.0,
        position=None,
    ):
        """
        Plot orbital from data.

        Args:
            name (str): plot name.
            shape (ndarray): (x,y,z) orbital shape.
            surface (ndarray, optional): (x,y,z) orbital colormap.
            size (float, optional): orbital size.
            point_size(float, optional): point size.
            spherical_plot (bool, optional): spherical-like plot ?
            color (str, optional): orbital color or colormap.
            opacity (float, optional): opacity, [0,1].
            position (ndarray): position (transformed).

        Note:
            - if surface is None, the same one of shape is used.
            - if size is positive, max. value is equivalent to size.
            - if size is negative, abs. value is scaled by size.
            - if point_size is None, no point is shown.
            - to remove object, use remove_actor(name).
        """
        if position is None:
            position = np.zeros(3, dtype=float)

        obj = create_orbital_data(shape=shape, surface=surface, size=size, spherical_plot=spherical_plot, point_size=point_size)
        if check_color(color):
            option_add = {"color": all_colors[color][0], "opacity": opacity}
        else:
            scalars = "surface"
            if scalars in obj.array_names:
                clim = get_data_range(obj[scalars])
                option_add = {
                    "cmap": color.strip("*"),
                    "scalars": scalars,
                    "clim": clim,
                    "opacity": opacity,
                    "show_scalar_bar": False,
                }
            else:
                option_add = {
                    "cmap": color.strip("*"),
                    "opacity": opacity,
                    "show_scalar_bar": False,
                }

        option = self.common_option(actor=name, positionT=position, obj=obj)
        option = option | option_add

        self.add_mesh(**option)

    # ==================================================
    def plot_stream_from_data(
        self,
        name,
        vector,
        shape,
        surface=None,
        size=1.0,
        length=0.2,
        width=0.01,
        offset=-0.43,
        abs_scale=False,
        color="coolwarm",
        component="abs",
        spherical_plot=False,
        shaft_R=1.0,
        tip_R=2.0,
        tip_length=0.25,
        opacity=1.0,
        position=None,
    ):
        """
        Plot stream from data (vectors in cartesian coordinate).

        Args:
            name (str): object name.
            vector (ndarray): stream vector [vx(x,y,z),vy(x,y,z),vz(x,y,z)] (cartesina).
            shape (ndarray): f(x,y,z) shape on which stream put (cartesian).
            surface (ndarray, optional): (x,y,z) orbital colormap.
            size (float, optional): shape size.
            length (float, optional): stream arrow size.
            width (float, optional): stream arrow width.
            offset (float, optional): stream arrow offest.
            abs_scale (bool, optional): stream arrow scaled ?
            color (str, optional): stream arrow color or colormap.
            component (str, optional): use component or abs, "x/y/z/abs".
            spherical_plot (bool, optional): spherical-like plot ?
            shaft_R (float, optional) :shaft radius.
            tip_R (float, optional): tip radius.
            tip_length (float, optional): tip length.
            opacity (float, optional): opacity, [0,1].
            position (ndarray): position (transformed).

        Note:
            - if size is negative, shape is normalized.
            - to remove object, use remove_actor(name).
        """
        component_str = {"abs": None, "x": 0, "y": 1, "z": 2}

        if position is None:
            position = np.zeros(3, dtype=float)
        component = component_str[component]

        obj = create_stream_data(
            shape=shape,
            surface=surface,
            vector=vector,
            size=size,
            length=length,
            width=width,
            offset=offset,
            abs_scale=abs_scale,
            shaft_radius=shaft_R,
            tip_radius=tip_R,
            tip_length=tip_length,
            spherical_plot=spherical_plot,
        )

        if check_color(color):
            option_add = {
                "color": all_colors[color][0],
                "opacity": opacity,
            }
        else:
            scalars = "GlyphVector"
            if scalars in obj.array_names:
                clim = get_data_range(obj[scalars])
                option_add = {
                    "clim": clim,
                    "scalars": scalars,
                    "cmap": color.strip("*"),
                    "show_scalar_bar": False,
                    "component": component,
                    "opacity": opacity,
                }
            else:
                option_add = {
                    "cmap": color.strip("*"),
                    "show_scalar_bar": False,
                    "opacity": opacity,
                }

        option = self.common_option(actor=name, positionT=position, obj=obj)
        option = option | option_add

        self.add_mesh(**option)

    # ==================================================
    # MultiPie interface
    # ==================================================
    def mp_set_group(self, group=None, status=None):
        """
        MultiPie: Set group or group status.

        Args:
            group (str, optional): group tag [default: C1].
            status (dict, optional): multipie status update dict.
        """
        self._mp_set_group(group, status)

    # ==================================================
    def _mp_set_group(self, group=None, status=None, keep_crystal=False):
        """
        MultiPie: Set group or group status.

        Args:
            group (str, optional): group tag [default: C1].
            status (dict, optional): multipie status update dict.
            keep_crystal (bool, optional): keep the crystal and the cell, e.g. those of an opened file ?

        :meta private:
        """
        if not check_multipie():
            raise Exception(multipie_message())
        from qtdraw.multipie.multipie_data import MultiPieData  # only with MultiPie: QtDraw also runs without it.

        self._mp_data = MultiPieData(self)
        self._mp_data.set_status(status, group)
        crystal = self._mp_data._crystal
        if not keep_crystal and self._status["crystal"] != crystal:  # the cell of the group, as the main window.
            self.set_crystal(crystal)
        self.document_changed.emit()

    # ==================================================
    def mp_add_site(self, site, size=None, color=None, opacity=None):
        """
        MultiPie: Add equivalent sites.

        Args:
            site (str): representative site.
            size (float, optional): size.
            color (str, optional): color.
            opacity (float, optional): opacity.
        """
        if self._mp_data is None:
            return

        self._mp_data.add_site(site, size, color, opacity)

    # ==================================================
    def mp_add_bond(self, bond, width=None, color=None, color2=None, opacity=None):
        """
        MultiPie: Add equivalent bonds.

        Args:
            bond (str): representative bond.
            width (float, optional): width.
            color (str, optional): color.
            color2 (str, optional): color2.
            opacity (float, optional): opacity.
        """
        if self._mp_data is None:
            return

        self._mp_data.add_bond(bond, width, color, color2, opacity)

    # ==================================================
    def mp_add_vector(
        self, vector_sb, type="Q", cartesian=True, average=False, length=None, width=None, color=None, opacity=None
    ):
        """
        MultiPie: Add transformed vectors at equivalent sites or bonds.

        Args:
            vector_sb (str): vector, "v # site_bond".
            type (str, optional): type of vector, Q/G/T/M.
            cartesian (bool, optional): cartesian vector ?
            average (bool, optional): average ?
            length (float, optional): length.
            width (float, optional): width.
            color (str, optional): color.
            opacity (float, optional): opacity.
        """
        if self._mp_data is None:
            return

        self._mp_data.add_vector(vector_sb, type, cartesian, average, length, width, color, opacity)

    # ==================================================
    def mp_add_orbital(self, orbital_sb, type="Q", average=False, size=None, color=None, opacity=None):
        """
        MultiPie: Add transformed orbitals at equivalent sites or bonds.

        Args:
            orbital_sb (str): orbital, "f(r) # site_bond".
            type (str, optional): type of orbital, Q/G/T/M.
            average (bool, optional): average ?
            size (float, optional): size.
            color (str, optional): color.
            opacity (float, optional): opacity.
        """
        if self._mp_data is None:
            return

        self._mp_data.add_orbital(orbital_sb, type, average, size, color, opacity)

    # ==================================================
    def mp_add_bond_definition(self, bond, length=None, width=None, color=None, opacity=None):
        """
        MultiPie: Create bond definition.

        Args:
            bond (str): representative bond.
            length (float, optional): length.
            width (float, optional): width.
            color (str, optional): color.
            opacity (float, optional): opacity.
        """
        if self._mp_data is None:
            return

        self._mp_data.add_bond_definition(bond, length, width, color, opacity)

    # ==================================================
    def mp_site_samb_list(self, site):
        """
        MultiPie: Create site SAMB list.

        Args:
            site (str): representative site.

        Returns:
            - (list) -- list of site SAMB, [str].
        """
        if self._mp_data is None:
            return

        return self._mp_data.site_samb_list(site)

    # ==================================================
    def mp_add_site_samb(self, tag, size=None, p_color=None, n_color=None, z_color=None, z_size=None):
        """
        MultiPie: Add site SAMB.

        Args:
            tag (str): site SAMB, obtained by mp_site_samb_list.
            size (float, optional): relative size.
            p_color (str, optional): positive SAMB color.
            n_color (str, optional): negative SAMB color.
            z_color (str, optional): zero SAMB color.
            z_size (float, optional): zero SAMB size.
        """
        self._mp_data.add_site_samb(tag, size, p_color, n_color, z_color, z_size)

    # ==================================================
    def mp_bond_samb_list(self, bond):
        """
        MultiPie: Create bond SAMB list.

        Args:
            bond (str): representative bond.

        Returns:
            - (list) -- list of bond SAMB, [str].
        """
        if self._mp_data is None:
            return

        return self._mp_data.bond_samb_list(bond)

    # ==================================================
    def mp_add_bond_samb(self, tag, width=None, p_color=None, n_color=None, z_color=None, z_width=None, a_size=None):
        """
        MultiPie: Add bond SAMB.

        Args:
            tag (str): bond SAMB, obtained by mp_bond_samb_list.
            width (float, optional): relative width.
            p_color (str, optional): positive SAMB color.
            n_color (str, optional): negative SAMB color.
            z_color (str, optional): zero SAMB color.
            z_width (float, optional): zero SAMB width.
            a_size (float, optional): relative arrow size.
        """
        self._mp_data.add_bond_samb(tag, width, p_color, n_color, z_color, z_width, a_size)

    # ==================================================
    def mp_vector_samb_list(self, site_bond, type="Q"):
        """
        MultiPie: Create vector SAMB list.

        Args:
            site_bond (str): representative site or bond.
            type (str, optional): type of vector, Q/G/T/M.

        Returns:
            - (dict) -- list of vector SAMB, Dict[samb_type, [str] ].
        """
        if self._mp_data is None:
            return

        return self._mp_data.vector_samb_list(site_bond, type)

    # ==================================================
    def mp_add_vector_samb(self, lc, length=None, width=None, color=None, opacity=None):
        """
        MultiPie: Add vector SAMB.

        Args:
            lc (str): linear combination of vector SAMBs, obtained by mp_vector_samb_list.
            length (float, optional): relative length.
            width (float, optional): relative width.
            color (str, optional): color.
            opacity (float, optional): opacity.
        """
        self._mp_data.add_vector_samb(lc, length, width, color, opacity)

    # ==================================================
    def mp_add_vector_samb_modulation(self, modulation_range, length=None, width=None, color=None, opacity=None):
        """
        MultiPie: Add vector SAMB with modulation (space group only; ignored with a warning for a point group).

        Args:
            modulation_range (str): modulation and range, "[[tag, coeff, k_vector, cos/sin]] : [r1, r2, r3]".
            length (float, optional): relative length.
            width (float, optional): relative width.
            color (str, optional): color.
            opacity (float, optional): opacity.
        """
        self._mp_data.add_vector_samb_modulation(modulation_range, length, width, color, opacity)

    # ==================================================
    def mp_orbital_samb_list(self, site_bond, type="Q", rank=0):
        """
        MultiPie: Create orbital SAMB.

        Args:
            site_bond (str): representative site or bond.
            type (str, optional): type of orbital, Q/G/T/M.
            rank (int or str, optional): rank.

        Returns:
            - (dict) -- list of orbital SAMB, Dict[samb_type, [str] ].
        """
        if self._mp_data is None:
            return

        return self._mp_data.orbital_samb_list(site_bond, type, rank)

    # ==================================================
    def mp_add_orbital_samb(self, lc, size=None, color=None, opacity=None):
        """
        MultiPie: Add orbital SAMB.

        Args:
            lc (str): linear combination of orbital SAMBs, obtained by mp_orbital_samb_list.
            size (float, optional): relative size.
            color (str, optional): color.
            opacity (float, optional): opacity.
        """
        self._mp_data.add_orbital_samb(lc, size, color, opacity)

    # ==================================================
    def mp_add_orbital_samb_modulation(self, modulation_range, size=None, color=None, opacity=None):
        """
        MultiPie: Add orbital SAMB with modulation (space group only; ignored with a warning for a point group).

        Args:
            modulation_range (str): modulation and range, "[[tag, coeff, k_vector, cos/sin]] : [r1, r2, r3]".
            size (float, optional): relative size.
            color (str, optional): color.
            opacity (float, optional): opacity.
        """
        self._mp_data.add_orbital_samb_modulation(modulation_range, size, color, opacity)

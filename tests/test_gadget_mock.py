"""Run the Lua gadget against a mock of VCarve's Lua API (needs `pip install lupa`).

Checks that both gadgets compile under Lua 5.1 and 5.4, then runs:
  1. the one-shot build on a queued spec,
  2. the live gadget: first sync, an edit with the same stock (rebuild in place),
     and a stock change (new job).

Usage: python tests/test_gadget_mock.py <bridge_dir_with_job.lua>
"""
import os
import shutil
import sys
import tempfile
from pathlib import Path

import lupa

ROOT = Path(__file__).resolve().parent.parent
GADGET = ROOT / "gadget" / "Claude_Bridge"

MOCK = r'''
calls = {}
local function rec(name, ...) calls[#calls + 1] = name end
local function obj(cls, fields)
  fields = fields or {}
  return setmetatable(fields, { __index = function(t, k)
    local v = rawget(cls, k)
    if v ~= nil then return v end
    return function(...) rec(k) return true end
  end })
end

Point2D = function(x, y) return { x = x, y = y } end
Vector2D = function(x, y) return { x = x, y = y } end
TranslationMatrix2D = function(v) return v end
Box2D = function()
  local b = { pts = {} }
  function b:Merge(p) table.insert(self.pts, p) end
  return b
end
local ContourCls = {}
function ContourCls:AppendPoint(p) assert(p.x and p.y, "AppendPoint needs Point2D") self.n = self.n + 1 end
function ContourCls:LineTo(p) assert(p.x and p.y) self.n = self.n + 1 end
function ContourCls:ArcTo(p, c, ccw) assert(p.x and c.x and type(ccw) == "boolean", "ArcTo(end, centre, ccw)") self.n = self.n + 1 end
Contour = function(tol) return obj(ContourCls, { n = 0 }) end

g_objects = 0
local CadCls = {}
function CadCls:InsertToolpathTabAtPoint(p) assert(p.x) g_tabs = (g_tabs or 0) + 1 end
CreateCadContour = function(c) assert(c.n >= 2, "contour too short") g_objects = g_objects + 1 return obj(CadCls, { contour = c }) end

local function new_layer(name)
  local L = { name = name, objs = {} }
  function L:AddObject(o, sel) table.insert(self.objs, o) end
  return L
end
g_layers = {}
local LM = {}
function LM:GetLayerWithName(n) if not g_layers[n] then g_layers[n] = new_layer(n) end return g_layers[n] end
function LM:RemoveLayer(l) g_layers[l.name] = nil g_removed = (g_removed or 0) + 1 end

local SelCls = {}
function SelCls:Clear() self.items = {} end
function SelCls:Add(o, a, b) table.insert(self.items, o) end
function SelCls:GroupSelectionFinished() end
function SelCls:GetHeadPosition() return nil end
g_job = nil
VectricJob = function()
  if not g_job then return { Exists = false } end
  return g_job
end
CreateNewJob = function(name, bounds, thick, mm, zsurf)
  assert(type(name) == "string" and bounds.pts and type(thick) == "number" and type(mm) == "boolean")
  g_jobs_created = (g_jobs_created or 0) + 1
  g_layers = {}
  g_job = obj({}, { Exists = true, LayerManager = obj(LM), Selection = obj(SelCls, { items = {} }) })
  function g_job:Refresh2DView() end
  return true
end
CloseCurrentJob = function() g_job = nil end
ForceCloseCurrentJob = function() g_job = nil g_force_closed = (g_force_closed or 0) + 1 end

Tool = setmetatable({ END_MILL = 0, BALL_NOSE = 1, INCHES_MIN = 0, MM_MIN = 1 }, { __call = function(_, name, t)
  assert(type(name) == "string") return { } end })
ProfileParameterData = setmetatable({ CLIMB_DIRECTION = 0, CONVENTIONAL_DIRECTION = 1, PROFILE_OUTSIDE = 0, PROFILE_INSIDE = 1, PROFILE_ON = 2 },
  { __call = function() return {} end })
PocketParameterData = function() return {} end
DrillParameterData = function() return {} end
RampingData = function() return {} end
LeadInOutData = function() return {} end
ToolpathPosData = function() return {} end
GeometrySelector = function() return {} end
g_toolpaths = {}
local TPM = {}
function TPM:CreateProfilingToolpath(name, tool, d, r, l, pos, gs, prev, warn)
  assert(d.CutDepth and d.ProfileSide ~= nil, "profile data missing")
  assert(#g_job.Selection.items > 0, "nothing selected")
  local id = setmetatable({ n = #g_toolpaths + 1 }, { __tostring = function(u) return "luaUUID: " .. u.n end })
  -- the toolpath's own Id is a different userdata with the same text, like VCarve
  local own = setmetatable({ n = #g_toolpaths + 1 }, { __tostring = function(u) return "luaUUID: " .. u.n end })
  g_toolpaths[#g_toolpaths + 1] = { Id = own, Name = name, sel = #g_job.Selection.items, tabs = d.UseTabs }
  return id
end
function TPM:CreatePocketingToolpath(name) local id = "tp" .. (#g_toolpaths + 1) g_toolpaths[#g_toolpaths + 1] = { Id = id, Name = name } return id end
function TPM:CreateDrillingToolpath(name) local id = "tp" .. (#g_toolpaths + 1) g_toolpaths[#g_toolpaths + 1] = { Id = id, Name = name } return id end
-- VCarve 10.5: no Find(); toolpaths live in a node tree, ids are luaUUID userdata
function TPM:GetActiveSideNode()
  local root = { kids = {} }
  for _, t in ipairs(g_toolpaths) do
    local n = { tp = t }
    function n:GetToolpath() return self.tp end
    function n:HasChildren() return false end
    table.insert(root.kids, n)
  end
  function root:GetToolpath() return nil end
  function root:HasChildren() return #self.kids > 0 end
  function root:GetNumberOfChildren() return #self.kids end
  function root:GetChild(i) return self.kids[i + 1] end
  return root
end
function TPM:DeleteAllToolpaths() g_toolpaths = {} end
ToolpathManager = function() return obj(TPM) end
local Saver = {}
function Saver:GetPostWithName(n) assert(n:find("Shapeoko")) return { name = n } end
function Saver:AddToolpath(t) self.n = self.n + 1 end
function Saver:SaveToolpaths(post, file, b) g_saved = file g_saved_n = self.n return true end
ToolpathSaver = function() return obj(Saver, { n = 0 }) end
SaveCurrentJobAs = function(f) g_crv = f return true end
MessageBox = function(m) g_msg = m end
DisplayMessageBox = MessageBox

local Dlg = {}
function Dlg:AddLabelField(id, t) self.labels[id] = t end
function Dlg:UpdateLabelField(id, t) self.labels[id] = t end
function Dlg:ShowDialog() return true end
HTML_Dialog = function() g_dialog = obj(Dlg, { labels = {} }) return g_dialog end
'''


def run(lua_version, bridge):
    lua = lupa.LuaRuntime(unpack_returned_tuples=True) if lua_version == "default" else lua_version.LuaRuntime(unpack_returned_tuples=True)
    g = lua.globals()
    print("Lua:", lua.eval("_VERSION"))
    # compile check
    for f in sorted(GADGET.iterdir()):
        src = f.read_text(encoding="utf-8")
        ok, err = lua.execute("return function(s) local f, e = (loadstring or load)(s) return f ~= nil, e end")(src)
        assert ok, f"{f.name}: {err}"
        print("  compiles:", f.name)
    lua.execute(MOCK)
    # point the core at our bridge dir: os.getenv("USERPROFILE") .. "\\Documents\\VCarve Claude Bridge"
    home = Path(tempfile.mkdtemp(prefix="vcb_home_"))
    bd = home / "Documents" / "VCarve Claude Bridge"
    bd.mkdir(parents=True)
    shutil.copy(Path(bridge) / "job.lua", bd / "job.lua")
    lua.execute(f'local real = os.getenv; os.getenv = function(k) if k == "USERPROFILE" then return [[{home}]] end return real(k) end')
    gadget_dir = str(GADGET).replace("/", "\\") + "\\"
    # debug.getinfo(1).source is "@<path>" when loaded with loadfile/dofile
    one = lua.execute(f'return loadfile([[{gadget_dir}1.Claude_Bridge.lua]])')
    one()
    g.main(gadget_dir)
    print("  one-shot:", "objects", g.g_objects, "toolpaths", len(list(g.g_toolpaths.values())), "tabs", g.g_tabs,
          "gcode", g.g_saved, "n", g.g_saved_n, "crv", g.g_crv)
    report = (bd / "report.txt").read_text()
    print("  report:", report.splitlines()[0])
    assert report.startswith("STATUS: OK"), report
    assert (bd / "last_job.lua").exists() and not (bd / "job.lua").exists()

    # ---- live
    shutil.copy(bd / "last_job.lua", bd / "job.lua")
    lua.execute("g_job = nil; g_objects = 0; g_jobs_created = 0; g_toolpaths = {}")
    live = lua.execute(f'return loadfile([[{gadget_dir}2.Claude_Live.lua]])')
    live()
    g.main(gadget_dir)   # ShowDialog returns immediately in the mock
    dlg = g.g_dialog
    g.OnLuaButton_Poll(dlg)
    print("  live sync 1:", dlg.labels["Status"])
    assert g.g_jobs_created == 1 and "OK" in dlg.labels["Status"], dlg.labels["Log"]
    n_tp = len(list(g.g_toolpaths.values()))
    g.OnLuaButton_Poll(dlg)  # unchanged file: no rebuild
    assert g.g_jobs_created == 1
    # same stock edit -> rebuild in place
    text = (bd / "job.lua").read_text()
    (bd / "job.lua").write_text(text.replace("cut_depth = 0.52", "cut_depth = 0.51", 1), encoding="utf-8")
    g.OnLuaButton_Poll(dlg)
    print("  live sync 2:", dlg.labels["Status"], "| layers removed:", g.g_removed)
    assert g.g_jobs_created == 1 and g.g_removed and len(list(g.g_toolpaths.values())) == n_tp
    # stock change -> new job
    (bd / "job.lua").write_text(text.replace("width = ", "width = 1 + "), encoding="utf-8")
    g.OnLuaButton_Poll(dlg)
    print("  live sync 3:", dlg.labels["Status"], "| force closed:", g.g_force_closed)
    assert g.g_jobs_created == 2 and g.g_force_closed == 1
    rep = (bd / "report.txt").read_text()
    print("  live report:", rep.splitlines()[0])
    assert "Saved gcode" in rep and "ERROR" not in rep, rep


if __name__ == "__main__":
    bridge = sys.argv[1]
    run("default", bridge)
    try:
        import lupa.lua51 as l51
        run(l51, bridge)
    except ImportError:
        print("(no Lua 5.1 runtime in this lupa build)")
    print("ALL OK")

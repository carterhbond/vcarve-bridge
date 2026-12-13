-- VECTRIC LUA SCRIPT
--[[ =============================================================
|
|  Claude Bridge
|
|  Builds a complete VCarve job from a spec file written by the
|  "vcarve" MCP server (Claude plugin):
|
|     %USERPROFILE%\Documents\VCarve Claude Bridge\job.lua
|
|  The spec is a Lua table (see the MCP server for the format):
|  job size, vectors on layers, toolpaths (profile / pocket / drill),
|  tabs, and output (.crv and gcode via a post-processor).
|
|  Everything that happens is written to report.txt in the same folder
|  so Claude can read the result.
|
| ===============================================================
]]

local BRIDGE_DIR = (os.getenv("USERPROFILE") or "C:") .. "\\Documents\\VCarve Claude Bridge"
local SPEC_FILE = BRIDGE_DIR .. "\\job.lua"
local REPORT_FILE = BRIDGE_DIR .. "\\report.txt"

local report_lines = {}
local had_error = false

local function log(msg)
   report_lines[#report_lines + 1] = tostring(msg)
end

local function err(msg)
   had_error = true
   log("ERROR: " .. tostring(msg))
end

local function write_report(status)
   local f = io.open(REPORT_FILE, "w")
   if f then
      f:write("STATUS: " .. status .. "\n")
      f:write("TIME: " .. os.date("%Y-%m-%d %H:%M:%S") .. "\n")
      for _, l in ipairs(report_lines) do f:write(l .. "\n") end
      f:close()
   end
end

-- try a call, log failure, return ok, result
local function try(label, fn, ...)
   local ok, res = pcall(fn, ...)
   if not ok then
      err(label .. ": " .. tostring(res))
      return false, nil
   end
   return true, res
end

-- set a field on a Vectric object without aborting if the field is missing
local function setf(obj, field, value, label)
   if value == nil then return end
   local ok, e = pcall(function() obj[field] = value end)
   if not ok then
      log("WARN: could not set " .. (label or "") .. "." .. field .. " (" .. tostring(e) .. ")")
   end
end

------------------------------------------------------------------
-- Job
------------------------------------------------------------------
local function origin_offset(origin, w, h)
   origin = string.upper(origin or "BLC")
   if origin == "BLC" then return 0, 0
   elseif origin == "BRC" then return w, 0
   elseif origin == "TRC" then return w, h
   elseif origin == "TLC" then return 0, h
   elseif origin == "CENTER" or origin == "CENTRE" then return w / 2, h / 2
   end
   log("WARN: unknown xy_origin " .. tostring(origin) .. ", using BLC")
   return 0, 0
end

local function create_job(spec)
   local j = spec.job
   local job = VectricJob()
   if job.Exists then
      log("A job was already open; closing it (VCarve may ask to save it).")
      if CloseCurrentJob then pcall(CloseCurrentJob) end
      job = VectricJob()
      if job.Exists then
         err("Could not close the open job. Close it yourself and run Claude Bridge again.")
         return nil
      end
   end
   local ox, oy = origin_offset(j.xy_origin, j.width, j.height)
   local bounds = Box2D()
   bounds:Merge(Point2D(0 - ox, 0 - oy))
   bounds:Merge(Point2D(j.width - ox, j.height - oy))
   local z_on_surface = (j.z_origin or "surface") ~= "bed"
   local ok, created = try("CreateNewJob", CreateNewJob, j.name or "Claude Job", bounds, j.thickness, j.units == "mm", z_on_surface)
   if not ok or not created then
      err("CreateNewJob failed")
      return nil
   end
   log(string.format("Job created: %s  %gx%gx%g %s, origin %s, Z zero on %s",
      j.name or "Claude Job", j.width, j.height, j.thickness, j.units or "inches",
      j.xy_origin or "BLC", z_on_surface and "material surface" or "machine bed"))
   return VectricJob(), ox, oy
end

------------------------------------------------------------------
-- Vectors
------------------------------------------------------------------
-- segments: list of {x, y, bulge} ; bulge on a point applies to the
-- segment that leaves that point (DXF convention).
local function contour_from_points(pts, closed, ox, oy)
   local c = Contour(0.0)
   local n = #pts
   c:AppendPoint(Point2D(pts[1][1] - ox, pts[1][2] - oy))
   local last = closed and n or (n - 1)
   for i = 1, last do
      local p = pts[i]
      local q = pts[(i % n) + 1]
      local bulge = p[3] or 0
      local qx, qy = q[1] - ox, q[2] - oy
      if math.abs(bulge) < 1e-9 then
         c:LineTo(Point2D(qx, qy))
      else
         -- convert bulge to arc centre
         local px, py = p[1] - ox, p[2] - oy
         local dx, dy = qx - px, qy - py
         local chord = math.sqrt(dx * dx + dy * dy)
         local theta = 4 * math.atan(bulge)
         local r = chord / (2 * math.sin(theta / 2))
         local mx, my = (px + qx) / 2, (py + qy) / 2
         local d = r * math.cos(theta / 2)        -- signed distance from chord mid to centre
         local nx, ny = -dy / chord, dx / chord   -- left normal
         local cx, cy = mx + nx * d, my + ny * d
         if math.abs(bulge) > 1 + 1e-9 then
            -- more than a semicircle: split in two for safety
            -- (not needed for the shapes the server emits)
         end
         c:ArcTo(Point2D(qx, qy), Point2D(cx, cy), bulge > 0)
      end
   end
   return c
end

local function circle_contour(cx, cy, d, ox, oy)
   local r = d / 2
   cx, cy = cx - ox, cy - oy
   local c = Contour(0.0)
   local centre = Point2D(cx, cy)
   c:AppendPoint(Point2D(cx + r, cy))
   c:ArcTo(Point2D(cx - r, cy), centre, true)
   c:ArcTo(Point2D(cx + r, cy), centre, true)
   return c
end

local function build_vectors(job, spec, ox, oy)
   local by_layer = {}
   local count = 0
   for i, v in ipairs(spec.vectors or {}) do
      local layer_name = v.layer or "Layer 1"
      local layer = job.LayerManager:GetLayerWithName(layer_name)
      local contour
      local ok = true
      if v.type == "circle" then
         ok, contour = try("circle #" .. i, circle_contour, v.cx, v.cy, v.diameter, ox, oy)
      elseif v.type == "polyline" then
         ok, contour = try("polyline #" .. i, contour_from_points, v.points, v.closed ~= false, ox, oy)
      else
         err("vector #" .. i .. ": unknown type " .. tostring(v.type))
         ok = false
      end
      if ok and contour then
         local obj = CreateCadContour(contour)
         layer:AddObject(obj, true)
         by_layer[layer_name] = by_layer[layer_name] or {}
         table.insert(by_layer[layer_name], obj)
         count = count + 1
         for _, tp in ipairs(v.tabs or {}) do
            local tok = pcall(function() obj:InsertToolpathTabAtPoint(Point2D(tp[1] - ox, tp[2] - oy)) end)
            if not tok then log("WARN: could not add tab at " .. tp[1] .. "," .. tp[2]) end
         end
      end
   end

   for i, d in ipairs(spec.dxf_imports or {}) do
      job.Selection:Clear()
      local ok, imported = try("ImportDxfDwg " .. d.path, function() return job:ImportDxfDwg(d.path) end)
      if ok and imported then
         local layer_name = d.layer or "DXF"
         by_layer[layer_name] = by_layer[layer_name] or {}
         local sel = job.Selection
         local pos = sel:GetHeadPosition()
         local n = 0
         while pos ~= nil do
            local obj
            obj, pos = sel:GetNext(pos)
            table.insert(by_layer[layer_name], obj)
            n = n + 1
         end
         if d.offset then
            sel:Transform(TranslationMatrix2D(Vector2D(d.offset[1], d.offset[2])))
         end
         log("Imported " .. n .. " vectors from " .. d.path .. " (group '" .. layer_name .. "')")
         count = count + n
      else
         err("DXF import failed: " .. tostring(d.path))
      end
   end
   job.Selection:Clear()
   pcall(function() job:Refresh2DView() end)
   log("Vectors created: " .. count)
   return by_layer
end

------------------------------------------------------------------
-- Toolpaths
------------------------------------------------------------------
local function make_tool(t, in_mm)
   local ttype = Tool.END_MILL
   if t.type == "ball_nose" then ttype = Tool.BALL_NOSE end
   local tool = Tool(t.name or "Claude End Mill", ttype)
   setf(tool, "InMM", in_mm, "tool")
   setf(tool, "ToolDia", t.diameter, "tool")
   setf(tool, "Stepdown", t.stepdown, "tool")
   setf(tool, "Stepover", t.stepover, "tool")
   if in_mm then
      setf(tool, "RateUnits", Tool.MM_MIN, "tool")
   else
      setf(tool, "RateUnits", Tool.INCHES_MIN, "tool")
   end
   setf(tool, "FeedRate", t.feed, "tool")
   setf(tool, "PlungeRate", t.plunge, "tool")
   setf(tool, "SpindleSpeed", t.rpm, "tool")
   setf(tool, "ToolNumber", t.tool_number or 1, "tool")
   return tool
end

local function select_layer(job, objs)
   local sel = job.Selection
   sel:Clear()
   for _, obj in ipairs(objs) do
      sel:Add(obj, true, true)
   end
   pcall(function() sel:GroupSelectionFinished() end)
end

local function make_pos_data(spec)
   local pos = ToolpathPosData()
   local m = spec.machine or {}
   setf(pos, "SafeZGap", m.safe_z, "pos")
   setf(pos, "StartZGap", m.home_z, "pos")
   setf(pos, "HomeX", m.home_x, "pos")
   setf(pos, "HomeY", m.home_y, "pos")
   return pos
end

local function create_toolpath(job, spec, tp, by_layer, in_mm)
   local objs = by_layer[tp.layer]
   if not objs or #objs == 0 then
      err("Toolpath '" .. tp.name .. "': no vectors on layer '" .. tostring(tp.layer) .. "'")
      return nil
   end
   select_layer(job, objs)
   local tool = make_tool(tp.tool, in_mm)
   local pos_data = make_pos_data(spec)
   local geometry_selector = GeometrySelector()
   local manager = ToolpathManager()
   local id

   if tp.type == "profile" then
      local d = ProfileParameterData()
      setf(d, "StartDepth", tp.start_depth or 0, "profile")
      setf(d, "CutDepth", tp.cut_depth, "profile")
      setf(d, "CutDirection", tp.direction == "conventional" and ProfileParameterData.CONVENTIONAL_DIRECTION or ProfileParameterData.CLIMB_DIRECTION, "profile")
      local side = ProfileParameterData.PROFILE_OUTSIDE
      if tp.side == "inside" then side = ProfileParameterData.PROFILE_INSIDE
      elseif tp.side == "on" then side = ProfileParameterData.PROFILE_ON end
      setf(d, "ProfileSide", side, "profile")
      setf(d, "Allowance", tp.allowance or 0, "profile")
      setf(d, "KeepStartPoints", false, "profile")
      setf(d, "CreateSquareCorners", false, "profile")
      setf(d, "CornerSharpen", false, "profile")
      setf(d, "ProjectToolpath", false, "profile")
      if tp.tabs then
         setf(d, "UseTabs", true, "profile")
         setf(d, "TabLength", tp.tabs.length, "profile")
         setf(d, "TabThickness", tp.tabs.thickness, "profile")
         setf(d, "Use3dTabs", tp.tabs.triangular or false, "profile")
      else
         setf(d, "UseTabs", false, "profile")
      end
      local ramping = RampingData()
      if tp.ramp then
         setf(ramping, "DoRamping", true, "ramp")
         setf(ramping, "RampDistance", tp.ramp, "ramp")
      else
         setf(ramping, "DoRamping", false, "ramp")
      end
      local lead = LeadInOutData()
      local ok
      ok, id = try("CreateProfilingToolpath '" .. tp.name .. "'", function()
         return manager:CreateProfilingToolpath(tp.name, tool, d, ramping, lead, pos_data, geometry_selector, true, true)
      end)

   elseif tp.type == "pocket" then
      local d = PocketParameterData()
      setf(d, "StartDepth", tp.start_depth or 0, "pocket")
      setf(d, "CutDepth", tp.cut_depth, "pocket")
      setf(d, "CutDirection", tp.direction == "conventional" and ProfileParameterData.CONVENTIONAL_DIRECTION or ProfileParameterData.CLIMB_DIRECTION, "pocket")
      setf(d, "Allowance", tp.allowance or 0, "pocket")
      setf(d, "DoRasterClearance", tp.strategy == "raster", "pocket")
      setf(d, "RasterAngle", tp.raster_angle or 0, "pocket")
      local ok
      ok, id = try("CreatePocketingToolpath '" .. tp.name .. "'", function()
         return manager:CreatePocketingToolpath(tp.name, tool, nil, d, pos_data, geometry_selector, true, true)
      end)

   elseif tp.type == "drill" then
      local d = DrillParameterData()
      setf(d, "StartDepth", tp.start_depth or 0, "drill")
      setf(d, "CutDepth", tp.cut_depth, "drill")
      setf(d, "DoPecking", tp.peck ~= nil, "drill")
      setf(d, "PeckDistance", tp.peck, "drill")
      setf(d, "PeckRetractGap", tp.peck_retract, "drill")
      local ok
      ok, id = try("CreateDrillingToolpath '" .. tp.name .. "'", function()
         return manager:CreateDrillingToolpath(tp.name, tool, d, pos_data, geometry_selector, true, true)
      end)
   else
      err("Unknown toolpath type " .. tostring(tp.type))
   end

   job.Selection:Clear()
   if id == nil then
      err("Toolpath '" .. tp.name .. "' was not created")
      return nil
   end
   log(string.format("Toolpath created: %s (%s, %s %g dia, depth %g)", tp.name, tp.type,
      tp.tool.name or "tool", tp.tool.diameter, tp.cut_depth))
   return id
end

------------------------------------------------------------------
-- Output
------------------------------------------------------------------
local function find_toolpath(manager, id)
   local tp
   pcall(function() tp = manager:Find(id) end)
   if tp then return tp end
   local ok = pcall(function()
      local pos = manager:GetHeadPosition()
      while pos ~= nil do
         local t
         t, pos = manager:GetNext(pos)
         if t and tostring(t.Id) == tostring(id) then tp = t return end
      end
   end)
   return tp
end

local function save_gcode(spec, ids, names)
   local out = spec.output or {}
   if not out.gcode_file then return end
   local saver = ToolpathSaver()
   local post = saver:GetPostWithName(out.post or "Shapeoko (inch) (*.gcode)")
   if post == nil then
      err("Post-processor not found: " .. tostring(out.post))
      return
   end
   local manager = ToolpathManager()

   local function save(list, file)
      local s = ToolpathSaver()
      local n = 0
      for _, id in ipairs(list) do
         local t = find_toolpath(manager, id)
         if t then s:AddToolpath(t) n = n + 1 else err("Could not find toolpath id " .. tostring(id)) end
      end
      if n == 0 then return end
      local ok, res = try("SaveToolpaths " .. file, function() return s:SaveToolpaths(post, file, false) end)
      if ok and res ~= false then log("Saved gcode: " .. file .. " (" .. n .. " toolpaths)") end
   end

   if out.separate_files then
      for i, id in ipairs(ids) do
         local file = string.gsub(out.gcode_file, "(%.%w+)$", "_" .. string.format("%02d", i) .. "_" .. string.gsub(names[i], "[^%w]+", "_") .. "%1")
         save({ id }, file)
      end
   else
      save(ids, out.gcode_file)
   end
end

local function save_crv(spec)
   local out = spec.output or {}
   if not out.crv_file then return end
   local job = VectricJob()
   local attempts = {
      { "SaveCurrentJobAs", function() return SaveCurrentJobAs(out.crv_file) end },
      { "SaveCurrentJobTo", function() return SaveCurrentJobTo(out.crv_file) end },
      { "job:SaveAs", function() return job:SaveAs(out.crv_file) end },
      { "job:Save", function() return job:Save(out.crv_file) end },
   }
   for _, a in ipairs(attempts) do
      local ok, res = pcall(a[2])
      if ok and res ~= false then
         log("Saved project: " .. out.crv_file .. " (via " .. a[1] .. ")")
         return
      end
   end
   log("WARN: could not save the .crv automatically; use File > Save As. Target was " .. out.crv_file)
end

------------------------------------------------------------------
-- main
------------------------------------------------------------------
local function load_spec(path)
   if dofile then
      local ok, res = pcall(dofile, path)
      if ok then return true, res end
   end
   local f = io.open(path, "r")
   if not f then return false, "file not found" end
   local text = f:read("*a")
   f:close()
   local loader = loadstring or load
   local chunk, e = loader(text)
   if not chunk then return false, e end
   return pcall(chunk)
end

function main(script_path)
   local ok_load, spec = load_spec(SPEC_FILE)
   if not ok_load or type(spec) ~= "table" then
      log("Could not read " .. SPEC_FILE .. ": " .. tostring(spec))
      write_report("ERROR")
      MessageBox("Claude Bridge: no job file found.\n\nAsk Claude to queue a job, then run this gadget again.\n\n" .. SPEC_FILE)
      return false
   end
   log("Spec: " .. tostring(spec.id) .. "  " .. tostring(spec.job and spec.job.name))

   local job, ox, oy = create_job(spec)
   if not job then
      write_report("ERROR")
      MessageBox("Claude Bridge: could not create the job.\n\nSee " .. REPORT_FILE)
      return false
   end

   local in_mm = spec.job.units == "mm"
   local by_layer = build_vectors(job, spec, ox, oy)

   local ids, names = {}, {}
   for _, tp in ipairs(spec.toolpaths or {}) do
      local id = create_toolpath(job, spec, tp, by_layer, in_mm)
      if id then
         ids[#ids + 1] = id
         names[#names + 1] = tp.name
      end
   end

   if #ids > 0 then save_gcode(spec, ids, names) end
   save_crv(spec)

   pcall(function() job:Refresh2DView() end)

   local status = had_error and "PARTIAL" or "OK"
   write_report(status)
   -- mark spec as consumed so it is not built twice by accident
   os.rename(SPEC_FILE, BRIDGE_DIR .. "\\last_job.lua")

   local summary = "Claude Bridge: " .. status .. "\n\n" .. table.concat(report_lines, "\n")
   if #summary > 1500 then summary = string.sub(summary, 1, 1500) .. "\n..." end
   MessageBox(summary)
   return true
end

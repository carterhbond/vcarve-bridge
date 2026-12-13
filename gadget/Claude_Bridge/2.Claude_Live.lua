-- VECTRIC LUA SCRIPT
--[[ =============================================================
|  Claude Live - keep a window open and apply Claude's edits as they happen
|
|  While this window is open it checks job.lua every 2 seconds. When the
|  MCP server (in live mode) writes a new revision, the job is rebuilt:
|  same stock -> vectors and toolpaths are cleared and redrawn in place;
|  new stock size -> a fresh job is made. Gcode is re-saved on every build;
|  the .crv is saved when you press "Save .crv" or "Done".
|
|  If automatic checking does not run in your VCarve version, press
|  "Sync now" after Claude says it changed something.
| ===============================================================
]]

local here = debug.getinfo(1).source:sub(2):match("(.*\\)")
dofile(here .. "ClaudeCore.lua.shared")

g_last_text = nil     -- job.lua contents last built
g_last_spec = nil     -- spec last built
g_job_ours = false    -- the open job was made by this window
g_builds = 0

local function status_line(spec, status)
   return string.format("Rev %s built at %s: %s (%d toolpaths). Builds this session: %d",
      tostring(spec and spec.revision or "?"), os.date("%H:%M:%S"), status,
      spec and #(spec.toolpaths or {}) or 0, g_builds)
end

local function html_escape(s)
   return (string.gsub(s, "[<>&]", { ["<"] = "&lt;", [">"] = "&gt;", ["&"] = "&amp;" }))
end

local function sync(dialog, text)
   CB.reset_report()
   local ok, spec = CB.spec_from_text(text)
   g_last_text = text   -- never retry the same broken text in a loop
   if not ok or type(spec) ~= "table" then
      CB.err("Could not read job.lua: " .. tostring(spec))
      CB.write_report("ERROR (live)")
      pcall(function() dialog:UpdateLabelField("Status", "Could not read job.lua, waiting for the next change") end)
      return
   end
   CB.log("LIVE spec " .. tostring(spec.id) .. " rev " .. tostring(spec.revision or 1) .. "  " .. tostring(spec.job and spec.job.name))

   local job = VectricJob()
   local reuse = job.Exists and g_job_ours and CB.same_stock(g_last_spec, spec)
   if job.Exists and g_job_ours and not reuse then
      CB.log("Stock changed: making a new job")
      if ForceCloseCurrentJob then pcall(ForceCloseCurrentJob) end
   end

   local built = CB.build_all(spec, { reuse = reuse, old_spec = g_last_spec, save_gcode = true, save_crv = false })
   local status
   if built then
      g_job_ours = true
      g_last_spec = spec
      g_builds = g_builds + 1
      status = CB.had_error() and "PARTIAL" or "OK"
   else
      status = "ERROR"
   end
   CB.write_report(status .. " (live)")
   pcall(function() dialog:UpdateLabelField("Status", status_line(spec, status)) end)
   local log = CB.report_text()
   if #log > 1800 then log = string.sub(log, 1, 1800) .. "\n..." end
   pcall(function() dialog:UpdateLabelField("Log", html_escape(log)) end)
end

-- called by the hidden timer (JavaScript clicks it) and by the "Sync now" button
function OnLuaButton_Poll(dialog)
   local text = CB.read_text(CB.SPEC_FILE)
   if text and text ~= g_last_text then
      sync(dialog, text)
   end
   return true
end

function OnLuaButton_SyncNow(dialog)
   local text = CB.read_text(CB.SPEC_FILE)
   if not text then
      pcall(function() dialog:UpdateLabelField("Status", "No job.lua yet: ask Claude to turn on live mode and design something") end)
   else
      sync(dialog, text)
   end
   return true
end

function OnLuaButton_SaveCrv(dialog)
   if g_last_spec then
      CB.reset_report()
      CB.save_crv(g_last_spec)
      pcall(function() dialog:UpdateLabelField("Status", html_escape(CB.report_text())) end)
   end
   return true
end

local HTML = [[
<!DOCTYPE HTML PUBLIC "-//W3C//DTD HTML 4.01 Transitional//EN" "http://www.w3.org/TR/html4/loose.dtd">
<html><head>
<meta http-equiv="Content-Type" content="text/html; charset=iso-8859-1">
<title>Claude Live</title>
<style type="text/css">
body { background-color: #efefef; font-family: Arial, Helvetica, sans-serif; font-size: 12px; margin: 10px; }
.h1 { font-size: 15px; font-weight: bold; }
.status { padding: 6px; background: #fff; border: 1px solid #ccc; margin: 8px 0; }
.log { font-family: Consolas, monospace; font-size: 11px; background: #fff; border: 1px solid #ccc; padding: 6px; height: 210px; overflow: auto; white-space: pre-wrap; }
.LuaButton, .FormButton { font-weight: bold; font-family: Arial, Helvetica, sans-serif; font-size: 12px; padding: 3px 10px; }
#Poll { display: none; }
</style>
<script type="text/javascript">
function tick() {
  try {
    var auto = document.getElementById("Auto");
    if (auto && auto.checked) { document.getElementById("Poll").click(); }
  } catch (e) {}
}
window.onload = function () { setInterval(tick, 2000); setTimeout(tick, 300); };
</script>
</head><body>
<div class="h1">Claude Live</div>
<div>Keep this window open while Claude edits your design. Changes are applied automatically.</div>
<div class="status"><span id="Status">Waiting for Claude's first change...</span></div>
<div><label><input type="checkbox" id="Auto" checked> Check for changes every 2 seconds</label></div>
<div class="log"><span id="Log"></span></div>
<br>
<input type="button" class="LuaButton" id="Poll" value="Poll">
<input type="button" class="LuaButton" id="SyncNow" value="Sync now">
<input type="button" class="LuaButton" id="SaveCrv" value="Save .crv">
&nbsp;&nbsp;
<input type="button" class="FormButton" id="ButtonOK" value="Done">
</body></html>
]]

function main(script_path)
   local dialog = HTML_Dialog(true, HTML, 560, 470, "Claude Live")
   dialog:AddLabelField("Status", "Waiting for Claude's first change...")
   dialog:AddLabelField("Log", "")
   dialog:ShowDialog()
   -- window closed: keep the last build and save the project
   if g_last_spec then
      CB.reset_report()
      CB.save_crv(g_last_spec)
      CB.write_report("OK (live session ended)")
   end
   return true
end

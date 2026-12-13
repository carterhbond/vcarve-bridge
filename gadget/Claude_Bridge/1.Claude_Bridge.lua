-- VECTRIC LUA SCRIPT
--[[ =============================================================
|  Claude Bridge - build the queued job once
|
|  Reads %USERPROFILE%\Documents\VCarve Claude Bridge\job.lua (written by
|  the "vcarve" MCP server), builds the job, toolpaths, saves .crv + gcode,
|  writes report.txt. For live editing use "Claude Live" instead.
| ===============================================================
]]

local here = debug.getinfo(1).source:sub(2):match("(.*\\)")
dofile(here .. "ClaudeCore.lua.shared")

function main(script_path)
   CB.reset_report()
   local text = CB.read_text(CB.SPEC_FILE)
   local ok, spec = false, nil
   if text then ok, spec = CB.spec_from_text(text) end
   if not ok or type(spec) ~= "table" then
      CB.log("Could not read " .. CB.SPEC_FILE .. ": " .. tostring(spec))
      CB.write_report("ERROR")
      MessageBox("Claude Bridge: no job file found.\n\nAsk Claude to queue a job, then run this gadget again.\n\n" .. CB.SPEC_FILE)
      return false
   end
   CB.log("Spec: " .. tostring(spec.id) .. " rev " .. tostring(spec.revision or 1) .. "  " .. tostring(spec.job and spec.job.name))

   local job = CB.build_all(spec, { save_crv = true })
   if not job then
      CB.write_report("ERROR")
      MessageBox("Claude Bridge: could not create the job.\n\nSee " .. CB.REPORT_FILE)
      return false
   end

   local status = CB.had_error() and "PARTIAL" or "OK"
   CB.write_report(status)
   -- mark spec as consumed so it is not built twice by accident
   os.remove(CB.BRIDGE_DIR .. "\\last_job.lua")
   os.rename(CB.SPEC_FILE, CB.BRIDGE_DIR .. "\\last_job.lua")

   local summary = "Claude Bridge: " .. status .. "\n\n" .. CB.report_text()
   if #summary > 1500 then summary = string.sub(summary, 1, 1500) .. "\n..." end
   MessageBox(summary)
   return true
end

-- Nexus Workbench: print the plugins Lazy.nvim's parsed specification
-- declares, with the constraint that decides what `:Lazy update` may move
-- them to. Run by the nexus CLI inside a headless Neovim; prints only.
--
--   NEXUS-PLUGIN<TAB>name<TAB>constraint
--
-- constraint: "-" (follows its branch), "pin", "commit", "tag X", "version X".
-- The version rule mirrors lazy.manage.git.get_target.
local ok, Config = pcall(require, "lazy.core.config")
if not ok or type(Config.plugins) ~= "table" then
  os.exit(1)
end
local lines = {}
for name, plugin in pairs(Config.plugins) do
  if not (plugin._ and plugin._.is_local) then
    local version = plugin.version
    if version == nil and plugin.branch == nil then
      version = Config.options.defaults.version
    end
    local constraint = "-"
    if plugin.pin then
      constraint = "pin"
    elseif plugin.commit then
      constraint = "commit"
    elseif plugin.tag then
      constraint = "tag " .. tostring(plugin.tag)
    elseif version then
      constraint = "version " .. tostring(version)
    end
    lines[#lines + 1] = table.concat({ "NEXUS-PLUGIN", name, constraint }, "\t")
  end
end
table.sort(lines)
io.stdout:write(table.concat(lines, "\n") .. "\n")

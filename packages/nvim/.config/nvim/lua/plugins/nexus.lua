-- Nexus Workbench: the only departures from stock LazyVim.
-- Add your own plugin specs as further files in this directory.
return {
  -- Tokyo Night "night", matching the Nexus Micro Frame prompt.
  { "folke/tokyonight.nvim", opts = { style = "night" } },
  { "LazyVim/LazyVim", opts = { colorscheme = "tokyonight" } },
}

-- Risograph Cyber Neovim (rendered by riso-theme; edit the template).
-- Minimal and plugin-free. Syntax uses the terminal inks (legible on either
-- sheet), the chrome uses the theme roles.
if vim.loader then vim.loader.enable() end

-- Providers and bundled plugins nobody here uses: skipping them is most of
-- the startup time a plugin-free config has left.
for _, p in ipairs({ "python3", "ruby", "perl", "node" }) do
    vim.g["loaded_" .. p .. "_provider"] = 0
end
for _, p in ipairs({ "gzip", "tarPlugin", "zipPlugin", "tutor_mode_plugin",
                     "2html_plugin", "tohtml", "getscriptPlugin", "vimballPlugin" }) do
    vim.g["loaded_" .. p] = 1
end

vim.g.mapleader = " "

local opt = vim.opt
opt.number = true
opt.relativenumber = true
opt.tabstop = 4
opt.shiftwidth = 4
opt.expandtab = true
opt.smartindent = true
opt.wrap = false
opt.termguicolors = true
opt.signcolumn = "yes"
opt.updatetime = 250
opt.clipboard = "unnamedplus"
opt.ignorecase = true
opt.smartcase = true
opt.incsearch = true
opt.hlsearch = false
opt.scrolloff = 6
opt.splitright = true
opt.splitbelow = true
opt.undofile = true
opt.swapfile = false
opt.mouse = "a"
opt.laststatus = 2
opt.showmode = false
opt.cursorline = true
opt.list = true
opt.listchars = { tab = "» ", trail = "·", nbsp = "␣" }
opt.fillchars = { eob = " " }

local map = vim.keymap.set
map("n", "<leader>w", "<cmd>write<CR>", { desc = "write" })
map("n", "<leader>q", "<cmd>quit<CR>", { desc = "quit" })
map("n", "<leader>h", "<cmd>nohlsearch<CR>", { desc = "clear search" })
map("n", "<leader>t", "<cmd>terminal<CR>", { desc = "terminal" })
map("n", "<leader>e", "<cmd>Explore<CR>", { desc = "files" })
map("v", "<", "<gv")
map("v", ">", ">gv")

-- briefly mark what a yank took, like a stamp
vim.api.nvim_create_autocmd("TextYankPost", {
    callback = function() vim.highlight.on_yank({ higroup = "Visual", timeout = 150 }) end,
})

local bg, surface, alt, line = "@BG@", "@SURFACE@", "@SURFACE_ALT@", "@LINE@"
local fg, dim = "@FG@", "@FG_DIM@"
local accent, alert, hilite, extra = "@ACCENT@", "@ALERT@", "@HILITE@", "@EXTRA@"
local on_hilite, on_alert, on_accent = "@ON_HILITE@", "@ON_ALERT@", "@ON_ACCENT@"
local red, green, yellow, blue, violet, cyan = "@C1@", "@C2@", "@C3@", "@C4@", "@C5@", "@C6@"

vim.o.background = "@NVIM_BG@"
vim.cmd("highlight clear")
if vim.fn.exists("syntax_on") == 1 then vim.cmd("syntax reset") end
vim.g.colors_name = "risograph"

local hl = vim.api.nvim_set_hl
local groups = {
    Normal = { fg = fg, bg = surface },
    NormalFloat = { fg = fg, bg = surface },
    FloatBorder = { fg = line, bg = surface },
    FloatTitle = { fg = on_alert, bg = alert, bold = true },
    Comment = { fg = dim, italic = true },
    LineNr = { fg = dim },
    CursorLineNr = { fg = fg, bold = true },
    CursorLine = { bg = alt },
    ColorColumn = { bg = alt },
    Visual = { fg = on_hilite, bg = hilite },
    Search = { fg = on_hilite, bg = hilite },
    CurSearch = { fg = on_alert, bg = alert, bold = true },
    IncSearch = { fg = on_alert, bg = alert, bold = true },
    MatchParen = { fg = on_accent, bg = accent, bold = true },
    NonText = { fg = line },
    Whitespace = { fg = line },
    EndOfBuffer = { fg = surface },
    Folded = { fg = dim, bg = alt },
    Constant = { fg = cyan },
    String = { fg = green },
    Character = { fg = green },
    Number = { fg = cyan },
    Boolean = { fg = cyan, bold = true },
    Identifier = { fg = fg },
    Function = { fg = violet, bold = true },
    Statement = { fg = red, bold = true },
    Keyword = { fg = red, bold = true },
    Operator = { fg = fg },
    Type = { fg = blue },
    PreProc = { fg = violet },
    Special = { fg = cyan },
    Delimiter = { fg = dim },
    Underlined = { fg = accent, underline = true },
    Todo = { fg = on_hilite, bg = hilite, bold = true },
    Title = { fg = alert, bold = true },
    Directory = { fg = blue, bold = true },
    Error = { fg = on_alert, bg = alert },
    ErrorMsg = { fg = red, bold = true },
    WarningMsg = { fg = yellow, bold = true },
    MoreMsg = { fg = green, bold = true },
    Question = { fg = cyan, bold = true },
    StatusLine = { fg = surface, bg = fg, bold = true },
    StatusLineNC = { fg = dim, bg = alt },
    WinSeparator = { fg = line, bg = surface },
    VertSplit = { fg = line, bg = surface },
    TabLine = { fg = dim, bg = alt },
    TabLineFill = { bg = bg },
    TabLineSel = { fg = on_hilite, bg = hilite, bold = true },
    Pmenu = { fg = fg, bg = alt },
    PmenuSel = { fg = on_hilite, bg = hilite, bold = true },
    PmenuSbar = { bg = alt },
    PmenuThumb = { bg = line },
    SignColumn = { bg = surface },
    DiffAdd = { fg = green, bold = true },
    DiffChange = { fg = yellow },
    DiffDelete = { fg = red },
    DiffText = { fg = on_hilite, bg = hilite },
    Added = { fg = green },
    Changed = { fg = yellow },
    Removed = { fg = red },
    DiagnosticError = { fg = red },
    DiagnosticWarn = { fg = yellow },
    DiagnosticInfo = { fg = cyan },
    DiagnosticHint = { fg = dim },
    DiagnosticOk = { fg = green },
    DiagnosticUnderlineError = { sp = red, undercurl = true },
    DiagnosticUnderlineWarn = { sp = yellow, undercurl = true },
    SpellBad = { sp = red, undercurl = true },
    SpellCap = { sp = yellow, undercurl = true },
    ["@variable"] = { fg = fg },
    ["@variable.builtin"] = { fg = red },
    ["@function.builtin"] = { fg = violet },
    ["@constructor"] = { fg = blue },
    ["@markup.heading"] = { fg = alert, bold = true },
    ["@markup.link"] = { fg = accent, underline = true },
    ["@markup.raw"] = { fg = green },
}
for name, spec in pairs(groups) do hl(0, name, spec) end

-- The status line is a printed strip: mode stamp, file, position.
local modes = { n = "NORMAL", i = "INSERT", v = "VISUAL", V = "V-LINE", ["\22"] = "V-BLOCK",
                c = "COMMAND", R = "REPLACE", t = "TERMINAL", s = "SELECT" }
hl(0, "RisoMode", { fg = on_alert, bg = alert, bold = true })
function _G.riso_mode()
    return modes[vim.api.nvim_get_mode().mode:sub(1, 1)] or "?"
end
vim.o.statusline = table.concat({
    "%#RisoMode# %{v:lua.riso_mode()} %#StatusLine# ",
    "%{expand('%:t')==''?'[scratch]':expand('%:t')}",
    "%m%r",
    "%=",
    "%{&filetype}",
    "  %l:%c ",
})

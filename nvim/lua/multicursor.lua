local ns = vim.api.nvim_create_namespace("nvim.multicursor")

local function has_cursors()
  return #vim.api.nvim_buf_get_extmarks(0, ns, 0, -1, { limit = 1 }) > 0
end

local function at_edge(dir)
  local row = vim.api.nvim_win_get_cursor(0)[1]
  local last = vim.api.nvim_buf_line_count(0)
  return (dir > 0 and row >= last) or (dir < 0 and row <= 1)
end

local function add_cursor_vertical(dir, count)
  if at_edge(dir) then
    return
  end

  local row, col = unpack(vim.api.nvim_win_get_cursor(0))
  local existing = vim.api.nvim_buf_get_extmarks(0, ns, { row - 1, col }, { row - 1, col }, { limit = 1 })
  if #existing == 0 then
    vim.api.nvim_buf_set_extmark(0, ns, row - 1, col, {})
  end

  -- Matches vim-visual-multi: preserve starting virtual column, skip lines
  -- shorter than it, and only decrement count on valid line moves.
  local target_vcol = vim.fn.virtcol(".")
  local remaining = count
  while remaining > 0 and not at_edge(dir) do
    vim.cmd("normal! " .. (dir > 0 and "j" or "k"))
    local endcol = vim.fn.virtcol("$")
    if endcol <= 1 then
      endcol = 2
    end
    local col_now = vim.fn.virtcol(".")
    if not (col_now < target_vcol or col_now == endcol) then
      remaining = remaining - 1
    end
  end
end

-- vim-visual-multi replays motions at every cursor; native 'follow' does the same.
vim.o.follow = true

vim.keymap.set("n", "<C-S-Down>", function()
  add_cursor_vertical(1, vim.v.count1)
end, { desc = "Add cursor below" })

vim.keymap.set("n", "<C-S-Up>", function()
  add_cursor_vertical(-1, vim.v.count1)
end, { desc = "Add cursor above" })

-- Preserve VM's exit key: Esc in normal mode clears cursors, while leaving
-- Insert mode keeps them. Plain Esc behavior is unchanged when no cursors exist.
vim.keymap.set("n", "<Esc>", function()
  if has_cursors() then
    vim.api.nvim_buf_clear_namespace(0, ns, 0, -1)
  else
    vim.api.nvim_feedkeys(vim.keycode("<Esc>"), "n", false)
  end
end, { desc = "Exit multicursor or Esc" })

-- Native <C-LeftMouse> already toggles a cursor at click; keep the old alias.
vim.keymap.set("n", "<C-S-LeftMouse>", "<C-LeftMouse>", {
  remap = true,
  desc = "Add cursor at click",
})

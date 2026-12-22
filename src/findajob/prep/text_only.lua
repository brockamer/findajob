-- text_only.lua
-- Word files are made without images or raw formatting from the generated text.
-- Runs before the Word step (see docx_render.py).

-- An image becomes its caption text.
function Image(el)
  return el.caption
end

function RawInline()
  return {}
end

function RawBlock()
  return {}
end

-- An image that stands alone can come wrapped in a Figure that repeats the
-- caption. Keep the caption once.
function Figure(el)
  if #el.caption.long > 0 then
    return el.caption.long
  end
  return el.content
end

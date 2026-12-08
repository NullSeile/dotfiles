--!strict
-- Synchronized lyrics bar widget with karaoke highlighting.
-- Long lines keep the singing character centered in the widget.

-- One line of lyrics, published by the service, plus render-side flags.
export type LyricLine = {
  time: number, -- ms from song start; -1 marks unsynced/plain-text lyrics
  duration: number, -- ms; 0 when unknown
  text: string,
  chars: { number }?, -- per-character activation times in ms (enhanced lyrics)
  cue: boolean?, -- set on synthetic intro/interlude cue lines
}

type TrackState = {
  title: string,
  artist: string,
  album: string?,
  status: string,
  position: number, -- µs
  duration: number, -- µs
  playerInstance: string,
  trackId: string?,
  mediaUrl: string?,
}

type LineInfo = {
  key: string,
  index: number,
  line: LyricLine,
  progress: number, -- 0..1 through the current line/cue
  synced: boolean,
  position: number?, -- ms into the song when synced
}

type RowOpts = {
  key: string?,
  follow: boolean?, -- keep the singing playhead centered in the viewport
  position: number?,
  useGradient: boolean?,
  solid: boolean?, -- skip karaoke coloring entirely
  dim: boolean?, -- fixed inactive color
  cascade: boolean?,
  wave: boolean?,
  typewriter: boolean?,
  blink: boolean?,
  opacity: number?,
  fontScale: number?,
}

noctalia.setUpdateInterval(33)

-- ── Settings (widget scope; see [[widget.setting]] in plugin.toml) ──────────

local function stateString(value: any, fallback: string): string
  return if type(value) == "string" then value else fallback
end

local function cfgString(key: string, fallback: string): string
  return stateString(noctalia.getConfig(key), fallback)
end

local function cfgNumber(key: string, fallback: number): number
  local value = noctalia.getConfig(key)
  return if type(value) == "number" then value else fallback
end

local function cfgBool(key: string, fallback: boolean): boolean
  local value = noctalia.getConfig(key)
  return if type(value) == "boolean" then value else fallback
end

local maxChars = cfgNumber("max_chars", 15)
local charWidth = cfgNumber("char_width", 9)
local gradientOn = cfgBool("gradient", true)
local animation = cfgString("animation", "fade")
local cueFontMode = cfgString("cue_font_mode", "follow")
local cueFontFamily = cfgString("cue_font_family", "")
local karaokeEnabled = cfgBool("karaoke_enabled", true)
local karaokeRequireTiming = cfgBool("karaoke_require_timing", true)
local fontFamily = cfgString("font_family", "")
local fontSize = cfgNumber("font_size", 0)
local fontWeight = cfgString("font_weight", "normal")

local hideWhenPaused = cfgBool("hide_when_paused", false)
local hideWhenNoLyrics = cfgBool("hide_when_no_lyrics", false)
local lyricsOffsetMs = cfgNumber("lyrics_offset_ms", 0)
local activeColor = cfgString("active_color", "on_surface")
local inactiveColor = cfgString("inactive_color", "on_surface_variant")

-- ── Playback state mirrored from the service ────────────────────────────────

local track: TrackState? = nil
local lyrics: { LyricLine }? = nil
local playing = false
local sourceUsed = ""

local baselinePosition = 0 -- µs at baselineClock
local baselineClock = os.clock()
local lastClock = 0
local displayKey = ""
local displayedLine: LyricLine? = nil
local outgoingLine: LyricLine? = nil
local transitionElapsed = 0
local smoothProgress = 0

local FADE_OUT_MS = 130
local FADE_IN_MS = 260
local BLEND_MS = 350

local function clamp(value: number, low: number, high: number): number
  return math.min(high, math.max(low, value))
end

local function easeOutCubic(t: number): number
  local u = 1 - clamp(t, 0, 1)
  return 1 - u * u * u
end

-- Split into grapheme-ish chunks (UTF-8 code points).
local function toChars(text: string): { string }
  local chars: { string } = {}
  local i = 1
  while i <= #text do
    local byte = text:byte(i) or 0
    local length = 1
    if byte >= 0xF0 then length = 4
    elseif byte >= 0xE0 then length = 3
    elseif byte >= 0xC0 then length = 2 end
    chars[#chars + 1] = text:sub(i, i + length - 1)
    i = i + length
  end
  return chars
end

-- Fractional window (window_mode = "units"). Width is estimated in partial
-- cells, and an edge glyph stays mounted while it fades.
-- Approximate width of a character in cells, relative to a CJK-width unit.
local function charUnits(char: string): number
  if char == " " or char == "\t" then return 0.35 end
  local byte = char:byte(1) or 0
  if byte < 0x80 then
    if char:match("[%.,:;!'|ilI%-%(%)]") then return 0.38 end
    if char:match("[MW@#%%&]") then return 0.85 end
    return 0.58
  end
  return 1
end

-- Playback position in ms. The service publishes raw µs snapshots; we
-- interpolate locally from the instant this widget received them so karaoke
-- stays smooth between polls without running ahead of the player.
local function getRawProgressMs(): number
  local elapsed = if playing then (os.clock() - baselineClock) * 1000 else 0
  return baselinePosition / 1000 + elapsed
end

local function getProgressMs(): number
  return getRawProgressMs() + lyricsOffsetMs
end

local function hasLyrics(): boolean
  local list = lyrics
  return list ~= nil and #list > 0 and track ~= nil
end

local function getLineInfo(): LineInfo?
  local list = lyrics
  local currentTrack = track
  if list == nil or #list == 0 or currentTrack == nil then return nil end

  local position = getProgressMs()
  if list[1].time < 0 then
    return { key = "plain", index = 1, line = list[1], progress = 0, synced = false }
  end

  local index = 1
  for i = #list, 1, -1 do
    if list[i].time <= position then
      index = i
      break
    end
  end

  -- Storage-to-view: the same record carries the render flags (cue stays nil).
  local line = list[index]
  local startTime = line.time
  local durationMs: number? = if currentTrack.duration > 0 then currentTrack.duration / 1000 else nil
  local nextLine: LyricLine? = list[index + 1]
  local nextTime: number = if nextLine ~= nil then nextLine.time
    elseif durationMs ~= nil then durationMs
    else startTime + 4000
  local lineEnd = if line.duration ~= nil and line.duration > 0
    then math.min(nextTime, startTime + line.duration)
    else nextTime

  local progress = if lineEnd > startTime
    then clamp((position - startTime) / (lineEnd - startTime), 0, 1)
    else 1

  return {
    key = "line-" .. tostring(index),
    index = index,
    line = line,
    progress = progress,
    synced = true,
    position = position,
  }
end

local function trackKey(value: TrackState?): string
  if value == nil then return "" end
  local durationSeconds = math.floor(value.duration / 1000000)
  return value.playerInstance .. "|" .. (value.trackId or "") .. "|"
    .. value.title .. "|" .. value.artist .. "|" .. (value.album or "")
    .. "|" .. tostring(durationSeconds)
end

local function hasWordTiming(line: LyricLine?): boolean
  if line == nil then return false end
  local chars = line.chars
  if chars == nil or #chars < 2 then return false end
  local first = chars[1]
  for index = 2, #chars do
    if chars[index] ~= first then return true end
  end
  return false
end

local function getTrackLabel(): string
  local currentTrack = track
  if currentTrack == nil then return "--" end
  if currentTrack.artist ~= "" then
    return currentTrack.artist .. " - " .. currentTrack.title
  end
  return currentTrack.title
end

-- Fractional window. Distance in cells from the start of the line to the singing playhead.
-- chars[i] is already the time character i lights up.
local function playheadUnits(chars: { string }, times: { number }?, position: number?, progress: number): number
  local count = #chars
  if count == 0 then return 0 end
  local starts: { number } = {}
  local total = 0
  for index = 1, count do
    starts[index] = total
    total = total + charUnits(chars[index])
  end

  if times ~= nil and position ~= nil and #times >= count then
    local index = 1
    for i = 1, count do
      if times[i] <= position then
        index = i
      else
        break
      end
    end
    local here = starts[index] + charUnits(chars[index]) * 0.5
    if index < count and times[index + 1] > times[index] then
      local t = clamp((position - times[index]) / (times[index + 1] - times[index]), 0, 1)
      local there = starts[index + 1] + charUnits(chars[index + 1]) * 0.5
      return here + (there - here) * t
    end
    return here
  end

  return total * clamp(progress, 0, 1)
end

-- Slice a maxChars-wide window centered on playhead. lead/trail are 0..1 of
-- the edge characters that sit outside the viewport (used for opacity).
local function viewportRange(chars: { string }, playhead: number): (number, number, number, number, boolean)
  local count = #chars
  if count == 0 then return 1, 1, 0, 1, false end
  local starts: { number } = {}
  local total = 0
  for index = 1, count do
    starts[index] = total
    total = total + charUnits(chars[index])
  end
  if total <= maxChars then
    return 1, count, 0, 1, false
  end

  local startUnits = clamp(playhead - maxChars * 0.5, 0, total - maxChars)
  local endUnits = startUnits + maxChars
  local first = 1
  local lead = 0
  for index = 1, count do
    local width = charUnits(chars[index])
    if starts[index] + width > startUnits + 0.0001 then
      first = index
      lead = clamp((startUnits - starts[index]) / width, 0, 1)
      break
    end
  end

  local last = count
  local trail = 1
  for index = first, count do
    local width = charUnits(chars[index])
    if starts[index] + width >= endUnits - 0.0001 then
      last = index
      trail = clamp((endUnits - starts[index]) / width, 0, 1)
      break
    end
  end
  return first, last, lead, trail, true
end

-- One visible slice. lead/trail fade edge glyphs; only the fractional window uses them.
type LyricWindow = {
  first: number,
  last: number,
  lead: number,
  trail: number,
  windowed: boolean,
  reserveWidth: boolean, -- hold the bar open at maxChars * charWidth
  enter: boolean, -- trail fades the glyph after `last`; `last` itself stays fully drawn
  dimTail: boolean, -- darken the trailing glyphs while overflow has not started scrolling
}

local function unitsWindow(chars: { string }, times: { number }?, position: number?, progress: number, follow: boolean): LyricWindow
  local playhead = if follow then playheadUnits(chars, times, position, progress) else 0
  local first, last, lead, trail, windowed = viewportRange(chars, playhead)
  return {
    first = first,
    last = last,
    lead = lead,
    trail = trail,
    windowed = windowed,
    reserveWidth = true,
    enter = false,
    dimTail = false,
  }
end

-- Continuous 1-based playhead. Characters that share a timestamp are one word,
-- and the playhead travels through that word until the next later timestamp.
local function singingHead(chars: { string }, times: { number }?, position: number?, progress: number): number
  local count = #chars
  if count == 0 then return 1 end
  if times ~= nil and position ~= nil and #times >= count then
    local index = 1
    for i = 1, count do
      if times[i] <= position then
        index = i
      else
        break
      end
    end
    if index >= count then return count end
    local runStart = index
    while runStart > 1 and times[runStart - 1] == times[index] do
      runStart -= 1
    end
    local startTime = times[index]
    local endTime = times[index + 1]
    if endTime <= startTime then return index end
    local frac = clamp((position - startTime) / (endTime - startTime), 0, 1)
    return runStart + (index - runStart + 1) * frac
  end
  return 1 + clamp(progress, 0, 1) * math.max(0, count - 1)
end

-- Monospace window: exactly maxChars whole glyphs, centered on the singing one.
-- A shorter line is returned whole, so the widget shrinks to the text.
-- While the window slides, the leaving glyph fades out and the entering glyph
-- fades in. Both stay mounted, so the width does not change.
local function cellsWindow(chars: { string }, times: { number }?, position: number?, progress: number, follow: boolean): LyricWindow
  local count = #chars
  if count == 0 then
    return { first = 1, last = 1, lead = 0, trail = 1, windowed = false, reserveWidth = false, enter = false, dimTail = false }
  end
  if count <= maxChars then
    return { first = 1, last = count, lead = 0, trail = 1, windowed = false, reserveWidth = false, enter = false, dimTail = false }
  end
  local head = if follow then singingHead(chars, times, position, progress) else 1
  local margin = math.floor(maxChars / 2)
  local limit = count - maxChars + 1
  local raw = head - margin
  local sliding = raw > 1 and raw < limit
  local first = clamp(math.floor(raw), 1, limit)
  local slot = if sliding then raw - math.floor(raw) else 0
  local lastIndex = first + maxChars - 1
  local atStart = first == 1
  local hasMore = lastIndex < count
  -- Overflow that is still pinned to the start darkens its trailing glyphs.
  -- Once the window has left the start, the glyph past the slot fades in.
  local waiting = atStart and hasMore and not sliding
  local enter = hasMore and sliding and not atStart
  local trail = if enter then slot else 1
  return {
    first = first,
    last = lastIndex,
    lead = slot,
    trail = trail,
    windowed = true,
    reserveWidth = false,
    enter = enter,
    dimTail = waiting,
  }
end

local function lyricWindow(chars: { string }, times: { number }?, position: number?, progress: number, follow: boolean): LyricWindow
  if noctalia.getConfig("window_mode") == "units" then
    return unitsWindow(chars, times, position, progress, follow)
  end
  return cellsWindow(chars, times, position, progress, follow)
end

local function karaokeColor(charTime: number?, charProgress: number, position: number?, useGradient: boolean): string
  if charTime ~= nil and position ~= nil then
    if not useGradient then
      return if position >= charTime then activeColor else inactiveColor
    end
    if position >= charTime then return activeColor end
    local distance = charTime - position
    if distance >= BLEND_MS then return inactiveColor end
    local alpha = 1 - distance / BLEND_MS
    if alpha <= 0.5 then return inactiveColor end
    return activeColor .. "/" .. string.format("%.2f", math.max(0.72, alpha))
  end

  if not useGradient then
    return if smoothProgress >= charProgress then activeColor else inactiveColor
  end
  local distance = charProgress - smoothProgress
  if distance <= 0 then return activeColor end
  if distance >= 0.16 then return inactiveColor end
  local alpha = 1 - distance / 0.16
  if alpha <= 0.5 then return inactiveColor end
  return activeColor .. "/" .. string.format("%.2f", math.max(0.72, alpha))
end

local function buildLineRow(line: LyricLine | string, opts: RowOpts?): UiNode
  local options: RowOpts = if opts ~= nil then opts else {}
  local record: LyricLine?
  local text: string
  if type(line) == "table" then
    record = line
    text = line.text
  else
    record = nil
    text = line
  end
  local times: { number }? = if record ~= nil then record.chars else nil
  local isCue: boolean = record ~= nil and record.cue == true
  local chars: { string } = toChars(text)
  if #chars == 0 then chars = { " " } end

  local window = lyricWindow(chars, times, options.position, smoothProgress, options.follow == true)
  local first = window.first
  local last = window.last
  local lead = window.lead
  local trail = window.trail
  local windowed = window.windowed
  local enter = window.enter and last < #chars
  local endIndex = if enter then last + 1 else last
  local labels: { UiNode } = {}

  for sourceIndex = first, endIndex do
    local color = if options.dim == true then inactiveColor else activeColor

    if options.solid ~= true and options.dim ~= true then
      local progress = if #chars > 1 then (sourceIndex - 1) / (#chars - 1) else 0
      local charTime: number? = if times ~= nil then times[sourceIndex] else nil
      color = karaokeColor(charTime, progress, options.position, options.useGradient == true)
    end

    local alpha = 1
    if windowed then
      if sourceIndex == first and lead > 0 then alpha = alpha * (1 - lead) end
      if enter and sourceIndex == last + 1 then
        alpha = alpha * trail
      elseif sourceIndex == last and trail < 1 then
        alpha = alpha * trail
      end
      if window.dimTail then
        local fromEnd = last - sourceIndex
        if fromEnd == 0 then
          alpha = alpha * 0.38
        elseif fromEnd == 1 then
          alpha = alpha * 0.68
        end
      end
    end
    if options.cascade == true then
      local charProgress = (sourceIndex - first) / math.max(1, last - first)
      local cascadeProgress = clamp((transitionElapsed - FADE_OUT_MS) / 420, 0, 1)
      alpha = alpha * clamp((cascadeProgress - charProgress * 0.45) * 2.4, 0.08, 1)
    end
    if options.wave == true then
      local waveProgress = clamp((transitionElapsed - FADE_OUT_MS) / 650, 0, 1)
      local wave = 0.55 + 0.45 * math.sin(waveProgress * math.pi * 2 - sourceIndex * 0.78)
      alpha = alpha * (wave * (1 - waveProgress) + waveProgress)
    end
    if options.typewriter == true then
      local reveal = clamp((transitionElapsed - FADE_OUT_MS) / 520, 0, 1)
      local threshold = (sourceIndex - first) / math.max(1, last - first + 1)
      alpha = alpha * (if reveal >= threshold then 1 else 0.08)
    end
    if options.blink == true and transitionElapsed < FADE_OUT_MS + 540 then
      local blink = math.floor(math.max(0, transitionElapsed - FADE_OUT_MS) / 90) % 2
      alpha = alpha * (if blink == 0 then 0.35 else 1)
    end

    local fontScale = options.fontScale or 1
    labels[#labels + 1] = ui.label({
      key = "char-" .. tostring(sourceIndex),
      text = chars[sourceIndex],
      color = color,
      opacity = alpha,
      maxLines = 1,
      fontFamily = if isCue then
          (if cueFontMode == "custom" and cueFontFamily ~= "" then cueFontFamily else nil)
        elseif fontFamily ~= "" then fontFamily
        else nil,
      fontSize = if fontSize > 0 or fontScale < 1
          then math.max(6, (if fontSize > 0 then fontSize else 13) * fontScale)
        else nil,
      fontWeight = fontWeight,
    })
  end

  return ui.row({
    key = options.key or "line",
    gap = 0,
    align = "center",
    minWidth = if window.reserveWidth then maxChars * charWidth else nil,
    opacity = options.opacity or 1,
  }, labels)
end

-- Crossfade: outgoing line while fading out, incoming line fading in.
local function currentTransitionLine(info: LineInfo?): (LyricLine?, number)
  -- Let the first real lyric take over immediately after a cue line so
  -- karaoke feedback starts right away.
  if info ~= nil and outgoingLine ~= nil and outgoingLine.cue == true and info.line.cue ~= true then
    return info.line, 1
  end
  if animation == "none" or transitionElapsed >= FADE_OUT_MS then
    local opacity: number = if animation == "none"
      then 1
      else easeOutCubic((transitionElapsed - FADE_OUT_MS) / FADE_IN_MS)
    if animation == "pulse" and transitionElapsed < FADE_OUT_MS + 600 then
      opacity = opacity * (0.76 + 0.24 * math.sin(math.max(0, transitionElapsed - FADE_OUT_MS) / 75))
    end
    return (if info ~= nil then info.line else nil), opacity
  end
  return outgoingLine, 1 - easeOutCubic(transitionElapsed / FADE_OUT_MS)
end

local SOURCE_NAMES: { [string]: string } = {
  lrclib = "LRCLIB", netease = "NetEase", kugou = "Kugou",
  lrcmux = "lrcmux", lyricsplus = "LyricsPlus",
  cache = "Cache", external = "External",
}

-- Runtime validation at the trust boundary: state published by the service is
-- untyped until these normalize it.
local function asLyricLines(value: any): { LyricLine }?
  if type(value) ~= "table" then return nil end
  local lines: { LyricLine } = {}
  for _, item in ipairs(value :: { any }) do
    if type(item) == "table" then
      local record = item :: { [string]: any }
      local text = record.text
      if type(text) == "string" and text ~= "" then
        lines[#lines + 1] = {
          time = if type(record.time) == "number" then record.time else -1,
          duration = if type(record.duration) == "number" then record.duration else 0,
          text = text,
          chars = if type(record.chars) == "table" then record.chars else {},
          cue = record.cue == true,
        }
      end
    end
  end
  if #lines == 0 then return nil end
  return lines
end

local function asTrack(value: any): TrackState?
  if type(value) ~= "table" then return nil end
  local record = value :: { [string]: any }
  if type(record.title) ~= "string" or type(record.position) ~= "number" then return nil end
  return {
    title = record.title :: string,
    artist = stateString(record.artist, ""),
    album = stateString(record.album, ""),
    status = stateString(record.status, ""),
    position = record.position :: number,
    duration = if type(record.duration) == "number" then record.duration else 0,
    playerInstance = stateString(record.playerInstance, ""),
    trackId = stateString(record.trackId, ""),
    mediaUrl = stateString(record.mediaUrl, ""),
  }
end

local function render()
  if (hideWhenPaused and not playing) or (hideWhenNoLyrics and not hasLyrics()) then
    barWidget.setVisible(false)
    return
  end
  barWidget.setVisible(true)

  local useGradient = gradientOn
  local position = getProgressMs()
  local line: UiNode = nil

  local info = getLineInfo()
  if info ~= nil then
    local shownLine, opacity = currentTransitionLine(info)
    if shownLine ~= nil then
      local timedKaraoke = hasWordTiming(shownLine)
      local cueLine = shownLine.cue == true
      local karaokeActive = karaokeEnabled and shownLine == info.line and info.synced
        and (not karaokeRequireTiming or timedKaraoke or cueLine)
      line = buildLineRow(shownLine, {
        key = "current-" .. tostring(info.index),
        follow = shownLine == info.line and info.synced,
        position = position,
        useGradient = karaokeActive and useGradient,
        solid = not karaokeActive,
        cascade = karaokeActive and animation == "cascade",
        wave = karaokeActive and animation == "wave",
        typewriter = shownLine == info.line and animation == "typewriter",
        blink = shownLine == info.line and animation == "blink",
        opacity = opacity,
      })
    end
  end

  barWidget.render(ui.row({ gap = 6, align = "center" }, {line}))

  local tooltip = getTrackLabel()
  if sourceUsed ~= "" then
    tooltip = tooltip .. "\n" .. noctalia.tr("source_label") .. ": " .. (SOURCE_NAMES[sourceUsed] or sourceUsed)
  end
  if track ~= nil then
    tooltip = tooltip .. "\n" .. noctalia.tr("select_lyrics")
  end
  barWidget.setTooltip(tooltip)
end

function onClick()
  if track == nil then return end
  noctalia.togglePanel("nullptr/lyrics-bar:selector")
end

function update()
  local now = os.clock()
  local delta = if lastClock > 0 then now - lastClock else 0
  lastClock = now

  track = asTrack(noctalia.state.get("track"))
  lyrics = asLyricLines(noctalia.state.get("lyrics"))
  playing = noctalia.state.get("playing") == true
  sourceUsed = stateString(noctalia.state.get("lyrics_source_used"), "")

  local info = getLineInfo()
  local nextKey = if info ~= nil then info.key else "fallback"
  if nextKey ~= displayKey then
    outgoingLine = displayedLine
    displayKey = nextKey
    transitionElapsed = if animation == "none" then FADE_OUT_MS + FADE_IN_MS else 0
    smoothProgress = if info ~= nil then info.progress else 0
  else
    local target = if info ~= nil then info.progress else 0
    smoothProgress = smoothProgress + (target - smoothProgress) * math.min(1, delta * 8)
  end
  displayedLine = if info ~= nil then info.line else nil

  if playing then
    transitionElapsed = transitionElapsed + delta * 1000
  end

  render()
end

-- Interpolate from this widget's clock at receipt. The service publishes the
-- position sampled at poll time; starting the clock here keeps karaoke on that
-- snapshot until the next one arrives.
noctalia.state.watch("position", function(value: any)
  baselinePosition = if type(value) == "number" then value else 0
  baselineClock = os.clock()
end)

noctalia.state.watch("lyrics", function(value: any)
  lyrics = asLyricLines(value)
  displayKey = ""
  displayedLine = nil
  outgoingLine = nil
end)

noctalia.state.watch("playing", function(value: any)
  -- Preserve the interpolated position when pausing between service polls.
  local nowPlaying = value == true
  if playing and not nowPlaying then
    baselinePosition = getRawProgressMs() * 1000
  end
  playing = nowPlaying
  baselineClock = os.clock()
end)

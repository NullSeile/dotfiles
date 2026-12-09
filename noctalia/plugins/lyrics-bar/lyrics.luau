--!strict
-- Minimal lyrics renderer: keeps only core playback UX.
-- Core features:
--   - synced line tracking
--   - per-character karaoke highlighting
--   - scrolling window with fixed edge fades
--   - fade-in on line change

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
  progress: number, -- 0..1 through current line
  synced: boolean,
  position: number?, -- ms into song when synced
}

noctalia.setUpdateInterval(33)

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
local fadeMs = cfgNumber("fade_ms", 260)
local karaokeEnabled = cfgBool("karaoke_enabled", true)
local karaokeRequireTiming = cfgBool("karaoke_require_timing", true)
local fontFamily = cfgString("font_family", "")
local fontSize = cfgNumber("font_size", 0)
local fontWeight = cfgString("font_weight", "normal")
local cueText = cfgString("cue_text", "•••••")
local cueFontMode = cfgString("cue_font_mode", "follow")
local cueFontFamily = cfgString("cue_font_family", "")
local hideWhenPaused = cfgBool("hide_when_paused", false)
local lyricsOffsetMs = cfgNumber("lyrics_offset_ms", 0)
local activeColor = cfgString("active_color", "on_surface")
local inactiveColor = cfgString("inactive_color", "on_surface_variant")

local track: TrackState? = nil
local lyrics: { LyricLine }? = nil
local playing = false
local sourceUsed = ""
local baselinePosition = 0 -- µs
local baselineClock = os.clock()
local lastClock = 0
local displayKey = ""
local transitionElapsed = 0

local BLEND_MS = 350

local SOURCE_NAMES: { [string]: string } = {
  lrclib = "LRCLIB", netease = "NetEase", kugou = "Kugou",
  lrcmux = "lrcmux", lyricsplus = "LyricsPlus",
  cache = "Cache", external = "External",
}

local function clamp(value: number, low: number, high: number): number
  return math.min(high, math.max(low, value))
end

local function easeOutCubic(t: number): number
  local u = 1 - clamp(t, 0, 1)
  return 1 - u * u * u
end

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

-- Turn a cue marker into a normal timed line so karaoke/scrolling share one path.
local function materializeCue(line: LyricLine, lineEnd: number): LyricLine
  local glyphs = toChars(cueText)
  local startTime = line.time
  local span = math.max(0, lineEnd - startTime)
  local times: { number } = {}
  if #glyphs > 0 then
    local last = math.max(1, #glyphs - 1)
    for index = 1, #glyphs do
      times[index] = startTime + span * (index - 1) / last
    end
  end
  return {
    time = startTime,
    duration = line.duration,
    text = cueText,
    chars = times,
    cue = true,
  }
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

  local line = list[index]
  local startTime = line.time
  local durationMs: number? = if currentTrack.duration > 0 then currentTrack.duration / 1000 else nil
  local nextLine: LyricLine? = list[index + 1]
  local nextTime: number = if nextLine ~= nil then nextLine.time
    elseif durationMs ~= nil then durationMs
    else startTime + 4000
  local lineEnd = if line.duration > 0 then math.min(nextTime, startTime + line.duration) else nextTime
  local progress = if lineEnd > startTime then clamp((position - startTime) / (lineEnd - startTime), 0, 1) else 1
  if line.cue == true then
    line = materializeCue(line, lineEnd)
  end

  return {
    key = "line-" .. tostring(index),
    index = index,
    line = line,
    progress = progress,
    synced = true,
    position = position,
  }
end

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

local EDGE_NEAR = 0.55
local EDGE_FAR = 0.28

local function viewportChars(chars: { string }, times: { number }?, position: number?, progress: number): (number, number)
  local count = #chars
  if count == 0 then return 1, 1 end
  if count <= maxChars then
    return 1, count
  end
  local head = singingHead(chars, times, position, progress)
  local margin = math.floor(maxChars * 0.3)
  local limit = count - maxChars + 1
  local raw = head - margin
  local first = clamp(math.floor(raw + 0.5), 1, limit)
  local lastIndex = first + maxChars - 1
  return first, lastIndex
end

local function karaokeColor(charTime: number?, charProgress: number, position: number?, progress: number): string
  if charTime ~= nil and position ~= nil then
    if position >= charTime then return activeColor end
    local distance = charTime - position
    if distance >= BLEND_MS then return inactiveColor end
    local alpha = 1 - distance / BLEND_MS
    if alpha <= 0.5 then return inactiveColor end
    return activeColor .. "/" .. string.format("%.2f", math.max(0.72, alpha))
  end
  return if progress >= charProgress then activeColor else inactiveColor
end

local function buildCoreRow(line: LyricLine, info: LineInfo, opacity: number): UiNode
  local chars = toChars(line.text)
  local isCue = line.cue == true
  if #chars == 0 then
    if isCue then
      return ui.row({
        key = "line-" .. tostring(info.index),
        gap = 0,
        align = "center",
        opacity = opacity,
      }, {})
    end
    chars = { " " }
  end
  local times = line.chars
  local first, last = viewportChars(chars, times, info.position, info.progress)
  local fadeLeft = first > 1
  local fadeRight = last < #chars
  local labels: { UiNode } = {}
  local karaokeActive = karaokeEnabled and info.synced
    and (not karaokeRequireTiming or hasWordTiming(line))

  for sourceIndex = first, last do
    local charProgress = if #chars > 1 then (sourceIndex - 1) / (#chars - 1) else 0
    local charTime: number? = if times ~= nil then times[sourceIndex] else nil
    local color = if karaokeActive
      then karaokeColor(charTime, charProgress, info.position, info.progress)
      else activeColor

    local alpha = 1
    if fadeLeft then
      if sourceIndex == first then
        alpha = EDGE_FAR
      elseif sourceIndex == first + 1 then
        alpha = EDGE_NEAR
      end
    end
    if fadeRight then
      if sourceIndex == last then
        alpha = EDGE_FAR
      elseif sourceIndex == last - 1 then
        alpha = EDGE_NEAR
      end
    end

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
      fontSize = if fontSize > 0 then fontSize else nil,
      fontWeight = fontWeight,
    })
  end

  return ui.row({
    key = "line-" .. tostring(info.index),
    gap = 0,
    align = "center",
    opacity = opacity,
  }, labels)
end

local function asLyricLines(value: any): { LyricLine }?
  if type(value) ~= "table" then return nil end
  local lines: { LyricLine } = {}
  for _, item in ipairs(value :: { any }) do
    if type(item) == "table" then
      local record = item :: { [string]: any }
      local isCue = record.cue == true
      local text = if type(record.text) == "string" then record.text :: string else ""
      if isCue or text ~= "" then
        lines[#lines + 1] = {
          time = if type(record.time) == "number" then record.time else -1,
          duration = if type(record.duration) == "number" then record.duration else 0,
          text = text,
          chars = if type(record.chars) == "table" then record.chars else {},
          cue = isCue,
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

local function getTrackLabel(): string
  local currentTrack = track
  if currentTrack == nil then return "--" end
  if currentTrack.artist ~= "" then
    return currentTrack.artist .. " - " .. currentTrack.title
  end
  return currentTrack.title
end

local function render()
  if (hideWhenPaused and not playing) or not hasLyrics() then
    barWidget.setVisible(false)
    return
  end
  barWidget.setVisible(true)

  local info = getLineInfo()
  local row: UiNode = nil
  if info ~= nil then
    local opacity = if fadeMs <= 0 then 1 else easeOutCubic(transitionElapsed / fadeMs)
    row = buildCoreRow(info.line, info, opacity)
  end
  barWidget.render(ui.row({ gap = 6, align = "center" }, {row}))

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
    displayKey = nextKey
    transitionElapsed = if fadeMs <= 0 then fadeMs else 0
  elseif fadeMs > 0 then
    transitionElapsed = transitionElapsed + delta * 1000
  end

  render()
end

noctalia.state.watch("position", function(value: any)
  baselinePosition = if type(value) == "number" then value else 0
  baselineClock = os.clock()
end)

noctalia.state.watch("lyrics", function(value: any)
  lyrics = asLyricLines(value)
  displayKey = ""
end)

noctalia.state.watch("playing", function(value: any)
  local nowPlaying = value == true
  if playing and not nowPlaying then
    baselinePosition = getRawProgressMs() * 1000
  end
  playing = nowPlaying
  baselineClock = os.clock()
end)

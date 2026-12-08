-- Recolors the room masks and sets the wallpaper.
--
-- Plugin getColor() only has the 16 active shell roles. The room needs both
-- modes of the derived surface containers, dark-mode terminal colors, and a
-- fully saturated shadow. colors.tpl is rendered by the theme template entry
-- (see templates.toml) into pluginDataDir()/colors.json, then this service
-- composites masks/ and calls setWallpaper.

local inFlight = false
local rerun = false

local function cfgBool(key: string, fallback: boolean): boolean
    local value = noctalia.getConfig(key)
    return if type(value) == "boolean" then value else fallback
end

local function pluginFile(name: string): string?
    local dir = noctalia.pluginDir()
    if dir == nil or dir == "" then
        return nil
    end
    return dir .. "/" .. name
end

local function quote(value: string): string
    return "'" .. (value:gsub("'", "'\\''")) .. "'"
end

local function schemeName(): string
    local source = noctalia.getSetting("theme.source")
    local name = nil
    if source == "community" then
        name = noctalia.getSetting("theme.community_palette")
    elseif source == "custom" then
        name = noctalia.getSetting("theme.custom_palette")
    elseif source == "wallpaper" then
        name = noctalia.getSetting("theme.wallpaper_scheme")
    else
        name = noctalia.getSetting("theme.builtin")
    end
    if type(name) ~= "string" then
        return "theme"
    end
    local trimmed = noctalia.string.trim(name)
    if trimmed == "" then
        return "theme"
    end
    return trimmed
end

local function retireLeftovers(dir: string)
    local names = noctalia.listDir(dir)
    if names == nil then
        return
    end
    for _, name in names do
        local cached = name:match("%-(light|dark)%-[0-9a-f]+%.png$") ~= nil
        local oldCache = name:match("^wallpaper%-[0-9a-f]+%.png$") ~= nil
        local leftover = oldCache
            or name == "wallpaper.png"
            or name == "wallpaper.png.stamp"
            or name:match("%.partial%.png$") ~= nil
            or name:match("%.stamp$") ~= nil
        if leftover and not cached then
            noctalia.removeFile(dir .. "/" .. name)
        end
    end
end

local function applyWallpaper(dir: string, path: string)
    if not noctalia.fileExists(path) then
        noctalia.log("cozy: missing " .. path)
        return
    end
    for _, display in noctalia.outputs() do
        noctalia.setWallpaperEnabled(display.name, true)
    end
    -- Each palette is its own path. Noctalia keeps the decoded image for a path,
    -- and a path that already exists on disk is not rendered again.
    noctalia.setWallpaper(path)
    retireLeftovers(dir)
    noctalia.log("cozy: wallpaper " .. path)
end

local function finishLater()
    inFlight = false
    if rerun then
        rerun = false
        generate()
    end
end

function generate()
    if inFlight then
        rerun = true
        return
    end
    if not noctalia.commandExists("uv") then
        noctalia.log("cozy: uv is not installed")
        return
    end
    local dataDir, dataErr = noctalia.pluginDataDir()
    if dataDir == nil or dataDir == "" then
        noctalia.log("cozy: plugin data directory is unavailable" .. (if dataErr then ": " .. dataErr else ""))
        return
    end
    local colorsPath = dataDir .. "/colors.json"
    local jobPath = dataDir .. "/job.json"
    local script = pluginFile("render.py")
    if script == nil then
        return
    end
    if not noctalia.fileExists(colorsPath) then
        noctalia.log("cozy: waiting for colors.json from the theme template")
        return
    end
    local text, readErr = noctalia.readFile(colorsPath)
    if text == nil then
        noctalia.log("cozy: " .. (readErr or "could not read colors.json"))
        return
    end
    local data, decodeErr = noctalia.json.decode(text)
    if type(data) ~= "table" then
        noctalia.log("cozy: colors.json " .. (decodeErr or "is not an object"))
        return
    end
    local themeMode = data.mode
    if themeMode ~= "light" and themeMode ~= "dark" then
        noctalia.log("cozy: colors.json mode must be light or dark")
        return
    end
    local palette = themeMode
    if cfgBool("invert", true) then
        palette = if themeMode == "dark" then "light" else "dark"
    end
    local colors = data[palette]
    if type(colors) ~= "table" then
        noctalia.log("cozy: colors.json is missing the " .. palette .. " palette")
        return
    end
    local job, encodeErr = noctalia.json.encode({ mode = palette, colors = colors })
    if job == nil then
        noctalia.log("cozy: " .. (encodeErr or "could not encode the render job"))
        return
    end
    local wrote, writeErr = noctalia.writeFile(jobPath, job)
    if not wrote then
        noctalia.log("cozy: " .. (writeErr or "could not write job.json"))
        return
    end

    inFlight = true
    local cmd = "PYTHONDONTWRITEBYTECODE=1 uv run "
        .. quote(script)
        .. " "
        .. quote(jobPath)
        .. " "
        .. quote(dataDir)
        .. " "
        .. quote(schemeName())
    local started = noctalia.runAsync(cmd, function(result)
        if result.timedOut then
            noctalia.log("cozy: render timed out")
            finishLater()
            return
        end
        if result.exitCode ~= 0 then
            local detail = noctalia.string.trim(result.stderr)
            if detail == "" then
                detail = noctalia.string.trim(result.stdout)
            end
            noctalia.log("cozy: render failed (" .. tostring(result.exitCode) .. ") " .. detail)
            finishLater()
            return
        end
        local path = nil
        for line in string.gmatch(result.stdout, "[^\n]+") do
            local trimmed = noctalia.string.trim(line)
            if trimmed ~= "" then
                path = trimmed
            end
        end
        if path == nil then
            noctalia.log("cozy: render printed no wallpaper path")
        else
            applyWallpaper(dataDir, path)
        end
        finishLater()
    end, 60000)
    if not started then
        inFlight = false
        noctalia.log("cozy: failed to start render")
    end
end

function onIpc(event: string, _payload: string?)
    if event == "generate" then
        generate()
    end
end

function onConfigChanged()
    generate()
end

generate()

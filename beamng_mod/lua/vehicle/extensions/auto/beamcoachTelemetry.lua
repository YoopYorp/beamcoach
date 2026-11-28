-- BeamCoach telemetry
-- Streams detailed data from the vehicle you're driving to BeamCoach on 127.0.0.1:4125 (UDP, 50 Hz):
-- exact pedal and steering inputs, true g-forces, rotation rates, engine/boost, and per-wheel
-- slip ratio, slip angle, suspension position, load and tyre temperature (when the game exposes them).
-- Installed and updated automatically by BeamCoach. Delete the beamcoach_telemetry mod folder to remove it.

local M = {}

local IP, PORT, HZ = "127.0.0.1", 4125, 50
local VERSION = 1

local udp = nil
local socketFailed = false
local acc = 0
local sinceLast = 0
local wheelInfo = nil
local prevHub = {}
local discoveryTimer = 0
local discoverySent = false
local seq = 0
local atan2 = math.atan2 or math.atan

local function num(x)
  if type(x) == "boolean" then return x and 1 or 0 end
  if type(x) == "number" and x == x and x ~= math.huge and x ~= -math.huge then return x end
  return nil
end

local function initSocket()
  if udp then return true end
  if socketFailed then return false end
  local ok, sock = pcall(require, "libs/luasocket/socket.socket")
  if not ok or type(sock) ~= "table" then ok, sock = pcall(require, "socket") end
  if not ok or type(sock) ~= "table" or not sock.udp then
    socketFailed = true
    log("E", "beamcoach", "LuaSocket not available - BeamCoach telemetry disabled")
    return false
  end
  udp = sock.udp()
  if not udp then socketFailed = true return false end
  udp:settimeout(0)
  return true
end

-- tiny JSON encoder for flat {key = number|string|{strings}} tables
local function enc(t)
  local parts = {}
  for k, v in pairs(t) do
    local tv = type(v)
    if tv == "number" then
      if v == math.floor(v) and math.abs(v) < 1e9 then
        parts[#parts + 1] = string.format('"%s":%d', k, v)
      else
        parts[#parts + 1] = string.format('"%s":%.5g', k, v)
      end
    elseif tv == "string" then
      parts[#parts + 1] = string.format('"%s":"%s"', k, (v:gsub('[%c"\\]', "")))
    elseif tv == "table" then
      local items = {}
      for _, s in ipairs(v) do items[#items + 1] = '"' .. tostring(s):gsub('[%c"\\]', "") .. '"' end
      parts[#parts + 1] = string.format('"%s":[%s]', k, table.concat(items, ","))
    end
  end
  return "{" .. table.concat(parts, ",") .. "}"
end

local function send(prefix, t)
  if not initSocket() then return end
  pcall(function() udp:sendto(prefix .. enc(t), IP, PORT) end)
end

local function frame()
  local fwd = obj:getDirectionVector()
  local up = obj:getDirectionVectorUp()
  return fwd, up, fwd:cross(up)
end

local function wheelList()
  if not wheels then return nil end
  return wheels.wheels or wheels.wheelRotators
end

local function buildWheels()
  wheelInfo = {}
  local list = wheelList()
  if type(list) ~= "table" then return end
  local fwd, up, right = frame()
  local seen = {}
  for k, w in pairs(list) do
    if type(w) == "table" and w.node1 and w.node2 then
      local ok, hub = pcall(function()
        return (obj:getNodePosition(w.node1) + obj:getNodePosition(w.node2)) * 0.5
      end)
      if ok and hub then
        local tag = tostring(w.name or k):upper()
        if not tag:match("^[FR][LR]$") then
          tag = ((hub:dot(fwd) > 0) and "F" or "R") .. ((hub:dot(right) > 0) and "R" or "L")
        end
        if not seen[tag] then        -- dual-wheel trucks: first wheel per corner
          seen[tag] = true
          wheelInfo[#wheelInfo + 1] = {w = w, tag = tag}
        end
      end
    end
  end
end

local function firstNum(t, keys)
  for _, k in ipairs(keys) do
    local v = num(t[k])
    if v then return v end
  end
  return nil
end

local LOAD_KEYS = {"downForceRaw", "downForce", "load", "contactForce"}
local TEMP_KEYS = {"tireTemperature", "tyreTemperature", "temperature", "surfaceTemperature", "coreTemperature",
                   "treadTemperature"}

local function wheelData(d, dt)
  if not wheelInfo then buildWheels() end
  if not wheelInfo or #wheelInfo == 0 then return end
  local fwd, up, right = frame()
  local refPos = obj:getPosition()
  for _, wi in ipairs(wheelInfo) do
    local w, tag = wi.w, wi.tag:lower()
    pcall(function()
      local p1, p2 = obj:getNodePosition(w.node1), obj:getNodePosition(w.node2)
      local hub = (p1 + p2) * 0.5
      local axle = (p2 - p1):normalized()
      -- suspension: hub height in the body's frame (BeamCoach compares it with the lap median)
      d["sus_" .. tag] = hub:dot(up)
      -- road-wheel angle relative to the body (front wheels show steering, rears show toe)
      d["ang_" .. tag] = math.deg(atan2(axle:dot(fwd), math.abs(axle:dot(right)) + 1e-6))
      -- hub velocity from its world position
      local hubW = refPos + hub
      local prev = prevHub[tag]
      prevHub[tag] = hubW
      if prev and dt > 0 then
        local hv = (hubW - prev) * (1 / dt)
        local roll = axle:cross(up):normalized()
        local vlong = hv:dot(roll)
        local vlat = hv:dot(axle)
        local av, radius = num(w.angularVelocity), num(w.radius)
        if math.abs(vlong) > 3 then
          d["sa_" .. tag] = math.deg(atan2(vlat, math.abs(vlong)))
          if av and radius then
            d["sr_" .. tag] = (math.abs(av) * radius - math.abs(vlong)) / math.abs(vlong)
          end
        end
      end
      local ld = firstNum(w, LOAD_KEYS)
      if ld then d["ld_" .. tag] = ld end
      local tt = firstNum(w, TEMP_KEYS)
      if tt then d["tt_" .. tag] = tt end
    end)
  end
end

local function engineData(d)
  if not powertrain or not powertrain.getDevice then return end
  pcall(function()
    local eng = powertrain.getDevice("mainEngine")
    if eng then
      d.etq = num(eng.outputTorque1)
    end
  end)
end

local function sample(dt)
  local e = electrics.values or {}
  local d = {v = VERSION, seq = seq}
  seq = seq + 1
  -- driver inputs (raw pedal/wheel) and what the car actually applied
  d.si = num(e.steering_input)
  d.sd = num(e.steering)
  d.ti = num(e.throttle_input)
  d.bi = num(e.brake_input)
  d.ci = num(e.clutch_input)
  d.t = num(e.throttle)
  d.b = num(e.brake)
  d.c = num(e.clutch)
  d.pb = num(e.parkingbrake_input) or num(e.parkingbrake)
  -- engine / gearbox
  d.rpm = num(e.rpm)
  d.gi = num(e.gearIndex)
  d.boost = num(e.turboBoost)
  d.eload = num(e.engineLoad)
  d.ws = num(e.wheelspeed)
  d.absa = num(e.absActive)
  d.tcsa = num(e.tcsActive)
  d.esca = num(e.escActive)
  -- body motion
  if sensors then
    d.gx = num(sensors.gx2) or num(sensors.gx)
    d.gy = num(sensors.gy2) or num(sensors.gy)
    d.gz = num(sensors.gz2) or num(sensors.gz)
  end
  pcall(function()
    d.yr = num(obj:getYawAngularVelocity())
    d.rr = num(obj:getRollAngularVelocity())
    d.pr = num(obj:getPitchAngularVelocity())
  end)
  engineData(d)
  wheelData(d, dt)
  send("BCT1", d)
end

local function numericKeys(t, limit)
  local out = {}
  if type(t) ~= "table" then return out end
  for k, v in pairs(t) do
    local tv = type(v)
    if tv == "number" or tv == "boolean" then out[#out + 1] = tostring(k) end
    if #out >= (limit or 200) then break end
  end
  table.sort(out)
  return out
end

-- Tells BeamCoach which values this game version exposes, so the analysis can grow with it.
local function discovery()
  local d = {v = VERSION}
  pcall(function() d.electrics = numericKeys(electrics.values, 300) end)
  pcall(function()
    local list = wheelList()
    if list then
      for _, w in pairs(list) do
        d.wheel = numericKeys(w, 200)
        break
      end
    end
  end)
  pcall(function() d.sensors = numericKeys(sensors, 100) end)
  pcall(function()
    local names = {}
    for name, dev in pairs(powertrain.getDevices()) do
      names[#names + 1] = tostring(name) .. ":" .. tostring(dev.type)
    end
    d.devices = names
    local eng = powertrain.getDevice("mainEngine")
    if eng then d.engine = numericKeys(eng, 200) end
  end)
  pcall(function()
    for _, dev in pairs(powertrain.getDevicesByType("differential")) do
      d.differential = numericKeys(dev, 200)
      break
    end
  end)
  pcall(function() d.vehicle = tostring(v.config and v.config.partConfigFilename or "") end)
  pcall(function()
    d.wheels_found = {}
    for _, wi in ipairs(wheelInfo or {}) do d.wheels_found[#d.wheels_found + 1] = wi.tag end
  end)
  send("BCD1", d)
end

local function updateGFX(dt)
  if playerInfo and playerInfo.firstPlayerSeated == false then return end   -- only the car you drive
  if not dt or dt <= 0 then return end                                        -- paused
  acc = acc + dt
  sinceLast = sinceLast + dt
  if acc < 1 / HZ then return end
  acc = 0
  local ok, err = pcall(sample, sinceLast)
  sinceLast = 0
  if not ok then log("E", "beamcoach", tostring(err)) end
  if not discoverySent then
    discoveryTimer = discoveryTimer + 1
    if discoveryTimer > HZ * 2 then
      discoverySent = true
      pcall(discovery)
    end
  end
end

local function onReset()
  wheelInfo = nil
  prevHub = {}
  discoverySent = false
  discoveryTimer = 0
end

M.updateGFX = updateGFX
M.onReset = onReset
M.onExtensionLoaded = function() onReset() end

return M

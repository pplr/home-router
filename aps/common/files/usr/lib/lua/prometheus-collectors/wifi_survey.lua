-- Channel survey of each radio's in-use channel, from `iw survey dump`.
--
-- Not shipped by OpenWrt: the stock `wifi` collector only has per-VAP
-- noise/signal, while channel occupancy (busy vs active time) is what
-- shows co-channel and neighbour interference. The `channel` label also
-- tracks DFS moves — after a radar hit hostapd switches channel and
-- never switches back by itself.
--
-- `radio` is the UCI wifi-device name, which apbuild numbers in
-- config.toml order, so rules can compare against the planned channel.
--
-- The *_milliseconds_total values are the driver's cumulative counters
-- for the current channel; they restart from 0 on a channel change or
-- radio reload, which rate() handles as an ordinary counter reset.

local ubus = require "ubus"

local function band_channel(freq)
  if freq >= 2412 and freq <= 2472 then return "2g", (freq - 2407) / 5 end
  if freq == 2484 then return "2g", 14 end
  if freq >= 5955 and freq <= 7115 then return "6g", (freq - 5950) / 5 end
  if freq >= 5150 and freq <= 5925 then return "5g", (freq - 5000) / 5 end
  return "unknown", 0
end

local function survey(ifname)
  local f = io.popen("iw dev " .. ifname .. " survey dump 2>/dev/null")
  if not f then return nil end
  local s, in_use
  for line in f:lines() do
    local freq = line:match("frequency:%s+(%d+) MHz")
    if freq then
      in_use = line:find("[in use]", 1, true) ~= nil
      if in_use then s = { freq = tonumber(freq) } end
    elseif in_use then
      local key, val = line:match("^%s+([%a ]+):%s+(%-?%d+)")
      if key then s[key] = tonumber(val) end
    end
  end
  f:close()
  return s
end

local function scrape()
  local metric_noise = metric("wifi_survey_noise_dbm", "gauge")
  local metric_active = metric("wifi_survey_active_milliseconds_total", "counter")
  local metric_busy = metric("wifi_survey_busy_milliseconds_total", "counter")
  local metric_receive = metric("wifi_survey_receive_milliseconds_total", "counter")
  local metric_transmit = metric("wifi_survey_transmit_milliseconds_total", "counter")

  local u = ubus.connect()
  local status = u:call("network.wireless", "status", {})
  u:close()

  if not status then
    return
  end

  for dev, dev_table in pairs(status) do
    -- Every VAP of a radio shares its channel; survey through the first.
    local intf = (dev_table['interfaces'] or {})[1]
    local s = intf and intf['ifname'] and survey(intf['ifname'])
    if s then
      local band, channel = band_channel(s.freq)
      local labels = {
        radio = dev,
        band = band,
        channel = string.format("%d", channel),
        frequency = s.freq,
      }
      if s["noise"] then metric_noise(labels, s["noise"]) end
      if s["channel active time"] then metric_active(labels, s["channel active time"]) end
      if s["channel busy time"] then metric_busy(labels, s["channel busy time"]) end
      if s["channel receive time"] then metric_receive(labels, s["channel receive time"]) end
      if s["channel transmit time"] then metric_transmit(labels, s["channel transmit time"]) end
    end
  end
end

return { scrape = scrape }

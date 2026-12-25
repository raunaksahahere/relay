-- Token buckets: checks every bucket and debits all of them or none.
-- ARGV: capacity, rate per ms, cost for each key. Returns {denied index, retry ms, levels...}.
local t = redis.call('TIME')
local now = t[1] * 1000 + t[2] / 1000
local n = #KEYS
local level, denied, retry = {}, 0, 0
for i = 1, n do
  local cap, rate, cost = tonumber(ARGV[i*3-2]), tonumber(ARGV[i*3-1]), tonumber(ARGV[i*3])
  local b = redis.call('HMGET', KEYS[i], 't', 'ts')
  local tokens = tonumber(b[1]) or cap
  local ts = tonumber(b[2]) or now
  tokens = math.min(cap, tokens + math.max(0, now - ts) * rate)
  level[i] = tokens
  if tokens < cost then
    local wait = cost > cap and -1 or math.ceil((cost - tokens) / rate)
    if denied == 0 or wait == -1 or (retry ~= -1 and wait > retry) then denied = i; retry = wait end
  end
end
local out = {denied, retry}
for i = 1, n do
  local cap, rate, cost = tonumber(ARGV[i*3-2]), tonumber(ARGV[i*3-1]), tonumber(ARGV[i*3])
  if denied == 0 then level[i] = level[i] - cost end
  redis.call('HSET', KEYS[i],
    't', string.format('%.6f', level[i]), 'ts', string.format('%.3f', now))
  redis.call('PEXPIRE', KEYS[i], math.ceil(2 * cap / rate) + 1000)
  out[i + 2] = math.floor(level[i])
end
return out

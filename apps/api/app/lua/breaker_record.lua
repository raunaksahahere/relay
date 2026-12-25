-- Outcome: success, failure or neutral (only frees the probe). Returns {from or "", to}.
local token, gen, outcome = ARGV[1], tonumber(ARGV[2]), ARGV[3]
local threshold, open_ms, probes = tonumber(ARGV[4]), tonumber(ARGV[5]), tonumber(ARGV[6])
redis.call('ZREM', KEYS[2], token)
local h = redis.call('HMGET', KEYS[1], 'state', 'gen', 'fails', 'ok')
local state, cur = h[1] or 'closed', tonumber(h[2]) or 0
if outcome == 'neutral' or gen ~= cur or state == 'open' then return {'', state} end
local from = state
if outcome == 'success' then
  if state == 'closed' then
    if (tonumber(h[3]) or 0) > 0 then redis.call('HSET', KEYS[1], 'fails', 0) end
    return {'', state}
  end
  local ok = (tonumber(h[4]) or 0) + 1
  if ok >= probes then
    redis.call('HSET', KEYS[1], 'state', 'closed', 'gen', cur + 1, 'fails', 0, 'ok', 0)
    redis.call('DEL', KEYS[2])
    return {from, 'closed'}
  end
  redis.call('HSET', KEYS[1], 'ok', ok)
  return {'', state}
end
local fails = (tonumber(h[3]) or 0) + 1
if state == 'half_open' or fails >= threshold then
  local t = redis.call('TIME')
  local now = t[1] * 1000 + math.floor(t[2] / 1000)
  redis.call('HSET', KEYS[1], 'state', 'open', 'gen', cur + 1, 'fails', fails, 'ok', 0,
             'until', now + open_ms)
  redis.call('DEL', KEYS[2])
  return {from, 'open'}
end
redis.call('HSET', KEYS[1], 'fails', fails)
return {'', state}

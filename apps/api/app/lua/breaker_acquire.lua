-- Returns {allowed, state, generation, is probe, retry in ms, moved to half-open}.
local t = redis.call('TIME')
local now = t[1] * 1000 + math.floor(t[2] / 1000)
local h = redis.call('HMGET', KEYS[1], 'state', 'gen', 'until')
local state, gen, till = h[1] or 'closed', tonumber(h[2]) or 0, tonumber(h[3]) or 0
local moved = 0
if state == 'open' then
  if now < till then return {0, state, gen, 0, till - now, 0} end
  state = 'half_open'; gen = gen + 1; moved = 1
  redis.call('HSET', KEYS[1], 'state', state, 'gen', gen, 'ok', 0)
  redis.call('DEL', KEYS[2])
end
if state == 'half_open' then
  redis.call('ZREMRANGEBYSCORE', KEYS[2], '-inf', now)
  if redis.call('ZCARD', KEYS[2]) >= tonumber(ARGV[2]) then return {0, state, gen, 0, 0, moved} end
  redis.call('ZADD', KEYS[2], now + tonumber(ARGV[3]), ARGV[1])
  redis.call('PEXPIRE', KEYS[2], tonumber(ARGV[3]))
  return {1, state, gen, 1, 0, moved}
end
return {1, state, gen, 0, 0, 0}

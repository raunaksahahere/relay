-- Tokens available now, without taking any.
local t = redis.call('TIME')
local now = t[1] * 1000 + t[2] / 1000
local cap, rate = tonumber(ARGV[1]), tonumber(ARGV[2])
local b = redis.call('HMGET', KEYS[1], 't', 'ts')
local tokens = tonumber(b[1]) or cap
return math.floor(math.min(cap, tokens + math.max(0, now - (tonumber(b[2]) or now)) * rate))

-- Stores a health check result and returns the previous status.
-- ARGV: ewma weight, status, now, latency, message, diagnosis, seconds until it is stale
local a = tonumber(ARGV[1])
local h = redis.call('HMGET', KEYS[1], 'status', 'avail')
local up = ARGV[2] == 'healthy' and 1 or 0
local avail = tonumber(h[2])
avail = avail and (avail * (1 - a) + up * a) or up
redis.call('HSET', KEYS[1], 'status', ARGV[2], 'avail', string.format('%.6f', avail),
           'ts', ARGV[3], 'lat', ARGV[4], 'msg', ARGV[5],
           'diag', ARGV[6], 'ttl', ARGV[7])
redis.call('EXPIRE', KEYS[1], 86400)
return h[1] or 'unknown'

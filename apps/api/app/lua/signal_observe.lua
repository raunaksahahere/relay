-- Moving averages of latency and error rate for one model.
local a = tonumber(ARGV[1])
local h = redis.call('HMGET', KEYS[1], 'lat', 'err', 'n')
local err = tonumber(h[2])
err = err and (err * (1 - a) + tonumber(ARGV[3]) * a) or tonumber(ARGV[3])
local set = {'err', string.format('%.6f', err), 'n', (tonumber(h[3]) or 0) + 1, 'ts', ARGV[4]}
if ARGV[2] ~= '' then
  local lat = tonumber(h[1])
  lat = lat and (lat * (1 - a) + tonumber(ARGV[2]) * a) or tonumber(ARGV[2])
  set[#set + 1] = 'lat'; set[#set + 1] = string.format('%.3f', lat)
end
redis.call('HSET', KEYS[1], unpack(set))
redis.call('EXPIRE', KEYS[1], 86400)
return 1

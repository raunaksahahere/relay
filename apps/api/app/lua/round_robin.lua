-- Smooth weighted round robin (the nginx algorithm) as one atomic step.
local total, best, bestw = 0, nil, nil
for i = 1, #ARGV, 2 do
  local w = tonumber(ARGV[i + 1])
  total = total + w
  local cur = redis.call('HINCRBY', KEYS[1], ARGV[i], w)
  if bestw == nil or cur > bestw then best = ARGV[i]; bestw = cur end
end
redis.call('HINCRBY', KEYS[1], best, -total)
redis.call('EXPIRE', KEYS[1], 86400)
return best

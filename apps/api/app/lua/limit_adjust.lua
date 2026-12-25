-- Reconciliation: positive credits return unused tokens, negative ones charge the excess.
-- Debt is capped at one bucket so a single bad estimate cannot block a tenant for long.
local cap, delta = tonumber(ARGV[1]), tonumber(ARGV[2])
local tokens = tonumber(redis.call('HGET', KEYS[1], 't'))
if tokens then
  tokens = math.max(-cap, math.min(cap, tokens + delta))
  redis.call('HSET', KEYS[1], 't', string.format('%.6f', tokens))
end
return 1

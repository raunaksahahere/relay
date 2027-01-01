-- Removes the given answers of a rule and returns how many went.
-- KEYS: all members, bytes, members of the rule, since when the rule's answers count.
-- ARGV: how long that mark is kept in ms, then the members.
-- The mark moves first, and always forward: semantic_put refuses what was begun before it. Without
-- a mark it refuses everything once, so losing it brings nothing back.
local t = redis.call('TIME')
local now = t[1] * 1000000 + t[2]
local since = tonumber(redis.call('GET', KEYS[4]) or 0)
if now <= since then now = since + 1 end
redis.call('SET', KEYS[4], string.format('%.0f', now), 'PX', ARGV[1])
local gone = 0
for i = 2, #ARGV do
  local member = ARGV[i]
  local partition, id, size = member:match('^[^|]*|[^|]*|[^|]*|[^|]*|([^|]*)|([^|]*)|(%d+)$')
  if redis.call('ZREM', KEYS[3], member) == 1 then gone = gone + 1 end
  redis.call('HDEL', 'sem:v:' .. partition, id)
  redis.call('HDEL', 'sem:a:' .. partition, id)
  redis.call('ZREM', 'sem:p:' .. partition, member)
  if redis.call('ZREM', KEYS[1], member) == 1 then redis.call('DECRBY', KEYS[2], size) end
end
return gone

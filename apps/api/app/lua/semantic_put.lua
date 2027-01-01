-- Keeps one answer for the semantic cache within three limits: of the partition, of the rule
-- and of the bytes that all teams share. Returns stored, evicted. Stored is -1 if the rule's answers
-- were removed since the request was begun.
--
-- KEYS: all members, bytes, members of the rule, members of the partition, vectors, answers,
-- since when the rule's answers count (see semantic_purge).
-- ARGV: member, ttl in ms, vector, answer, most per partition, most per rule, most bytes, the mark
-- that the request saw or '', how long a new mark is kept in ms.
-- A member is rule|key|project|end user|partition|id|bytes, so that whatever is kept can be
-- found and removed without looking through the keyspace.
local t = redis.call('TIME')
local now = t[1] * 1000 + math.floor(t[2] / 1000)
local since = redis.call('GET', KEYS[7])
if not since then
  redis.call('SET', KEYS[7], string.format('%.0f', t[1] * 1000000 + t[2]), 'PX', ARGV[9])
end
if since ~= ARGV[8] then return {-1, 0} end
local evicted = 0
local function drop(member)
  local rule, partition, id, size = member:match('^([^|]*)|[^|]*|[^|]*|[^|]*|([^|]*)|([^|]*)|(%d+)$')
  redis.call('HDEL', 'sem:v:' .. partition, id)
  redis.call('HDEL', 'sem:a:' .. partition, id)
  redis.call('ZREM', 'sem:p:' .. partition, member)
  redis.call('ZREM', 'sem:r:' .. rule, member)
  if redis.call('ZREM', KEYS[1], member) == 1 then redis.call('DECRBY', KEYS[2], size) end
end
for _, member in ipairs(redis.call('ZRANGEBYSCORE', KEYS[1], '-inf', now, 'LIMIT', 0, 100)) do drop(member) end
local function room(key, most)
  while redis.call('ZCARD', key) >= tonumber(most) do
    drop(redis.call('ZRANGE', key, 0, 0)[1]); evicted = evicted + 1
  end
end
local id, size = ARGV[1]:match('|([^|]*)|(%d+)$')
if tonumber(redis.call('GET', KEYS[2]) or 0) + size > tonumber(ARGV[7]) then return {0, evicted} end
room(KEYS[4], ARGV[5])
room(KEYS[3], ARGV[6])
local till = now + tonumber(ARGV[2])
redis.call('HSET', KEYS[5], id, ARGV[3])
redis.call('HSET', KEYS[6], id, ARGV[4])
for i = 1, 4 do if i ~= 2 then redis.call('ZADD', KEYS[i], till, ARGV[1]) end end
redis.call('INCRBY', KEYS[2], size)
for i = 4, 6 do redis.call('PEXPIRE', KEYS[i], ARGV[2]) end
return {1, evicted}

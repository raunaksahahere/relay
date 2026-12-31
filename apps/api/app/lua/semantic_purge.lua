-- Removes up to a number of a rule's answers and returns how many went and how many are left to look at.
-- KEYS: all members, bytes, members of the rule. ARGV: offset, count, then what each of
-- key, project and end user has to be, or '' for any.
local members = redis.call('ZRANGE', KEYS[3], ARGV[1], ARGV[1] + ARGV[2] - 1)
local gone = 0
for _, member in ipairs(members) do
  local key, project, user, partition, id, size =
    member:match('^[^|]*|([^|]*)|([^|]*)|([^|]*)|([^|]*)|([^|]*)|(%d+)$')
  if (ARGV[3] == '' or ARGV[3] == key) and (ARGV[4] == '' or ARGV[4] == project)
    and (ARGV[5] == '' or ARGV[5] == user) then
    redis.call('HDEL', 'sem:v:' .. partition, id)
    redis.call('HDEL', 'sem:a:' .. partition, id)
    redis.call('ZREM', 'sem:p:' .. partition, member)
    redis.call('ZREM', KEYS[3], member)
    if redis.call('ZREM', KEYS[1], member) == 1 then redis.call('DECRBY', KEYS[2], size) end
    gone = gone + 1
  end
end
return {gone, #members}

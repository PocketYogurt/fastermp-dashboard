-- Staff tools: a private notice or a warning to one player, sent from the web
-- dashboard over the server console. The console is the only source that may
-- name a target - a player's own client never chooses who is told off.

local notices = 0
local warnings = 0

-- <id> <short key> - the key prefix makes a stale id harmless: a reconnect can
-- reuse a number for somebody else, so the panel sends both.
local function target(args)
	local id = tonumber(args[1])
	if not id or id < 1 then
		return nil, "usage: <player id> <key prefix> <text>"
	end
	local p = player(id)
	if not p then
		return nil, "there is no player #" .. id
	end
	local prefix = args[2] or ""
	if prefix == "" or string.sub(p.key, 1, #prefix) ~= prefix then
		return nil, "that player has changed - refresh the list and try again"
	end
	return p
end

local function words(args)
	local out = {}
	for i = 3, #args do
		out[#out + 1] = args[i]
	end
	return table.concat(out, " ")
end

local function send(src, args, kind)
	if src ~= 0 then
		return -- console only: the dashboard writes these lines
	end
	local p, why = target(args)
	if not p then
		return print(kind .. ": " .. why)
	end
	local text = words(args)
	if text == "" then
		return print(kind .. ": say something")
	end
	if #text > 200 then
		text = string.sub(text, 1, 200)
	end
	if kind == "staffwarn" then
		warnings += 1
		notice(p.id, "Warning: " .. text)
		emit("stafftools:warned", p.id)
		print("staffwarn: warned #" .. p.id .. " " .. p.name .. " (" .. warnings .. " this run)")
	else
		notices += 1
		notice(p.id, "Staff: " .. text)
		print("staffnotice: sent to #" .. p.id .. " " .. p.name)
	end
end

register_command("staffnotice", function(src, args)
	send(src, args, "staffnotice")
end, {restricted = true, help = "A private notice to one player",
	usage = "/staffnotice <id> <key> <text>",
	details = {"id: the player's number", "key: their short key", "text: only they see it"}})

register_command("staffwarn", function(src, args)
	send(src, args, "staffwarn")
end, {restricted = true, help = "A recorded warning to one player",
	usage = "/staffwarn <id> <key> <text>",
	details = {"id: the player's number", "key: their short key", "text: only they see it"}})

register_command("staffstatus", function(src)
	if src ~= 0 then
		return
	end
	print("stafftools: " .. notices .. " notices, " .. warnings .. " warnings this run")
end, {restricted = true, help = "How many notices and warnings were sent"})

-- The F3 page's "ask for help" row lands here.
net.on("stafftools:help", function(src)
	local p = player(src)
	if not p then
		return
	end
	print("[staff] #" .. p.id .. " " .. p.name .. " asked for help (F3)")
	notice(p.id, "Staff have been asked for help.")
end)

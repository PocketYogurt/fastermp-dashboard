-- The F3 page: one row that asks the server for staff. Kept to the documented
-- ui.page shape - a title, and rows of id/label only. Nothing here chooses a
-- target: the server reads the sender from the event.

local function publish()
	if type(ui.page) ~= "function" then
		return -- older client, or F3 pages not available: nothing else to do
	end
	ui.page({ title = "Staff", rows = {
		{ id = "help", label = "Ask staff for help" },
	} })
end

on("menu_select", function(id)
	if id == "help" then
		net.emit("stafftools:help")
	end
end)

on("resource_started", function()
	publish()
end)

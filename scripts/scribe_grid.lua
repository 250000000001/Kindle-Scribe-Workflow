-- Scribe 2022 dark reader. No file writes outside the active display buffer.
local mode = arg[1] or "check"
local stride, height = 1872, 2480
local size = stride * height
local white, gray = string.char(255), string.char(240)
local function grid(data)
    local _, ngray = data:gsub(gray, "")
    local _, nwhite = data:gsub(white, "")
    if ngray < 12000 or nwhite < size * 0.70 then return {}, 0 end
    local count, rows = 0, {}
    for y=2,2478,2 do
        local start = y * stride
        local line = data:sub(start+1, start+stride)
        if line:find(gray,1,true) then
            local fixed = line:gsub("()"..gray, function(x)
                local p = start+x
                if x%4 == 0 and x<1860 and line:byte(x-1)==255 and line:byte(x+1)==255
                    and data:byte(p-stride)==255 and data:byte(p+stride)==255 then
                    count = count+1
                    return white
                end
            end)
            if fixed ~= line then rows[#rows+1] = {start,line,fixed} end
        end
    end
    if count < 12000 or count < ngray*0.80 then return {}, 0 end
    return rows, count
end

if mode=="test" then
    local normal=white:rep(stride)
    local pattern=(white:rep(3)..gray):rep(464)..white:rep(16)
    local sample=(normal..normal..pattern..normal):rep(height/4)
    local rows,n=grid(sample)
    assert(n==464*620 and #rows==620 and rows[1][3]==normal)
    assert(select(2,grid(normal:rep(height)))==0)
    assert(select(2,grid(gray:rep(size)))==0)
    assert(select(2,grid(sample:reverse()))==0)
    local marked=sample:sub(1,2*stride+2)..string.char(0)..sample:sub(2*stride+4)
    local out,k=grid(marked)
    assert(k==n-1 and out[1][3]:byte(3)==0 and out[1][3]:byte(4)==240)
    print("Synthetic screen tests passed")
    return
end

require("liblipclua")
local h=assert(lipc.init("com.local.scribeGrid"..(mode=="watch" and "Watch" or "Check")))
local function property(app,key)
    local ok,v=pcall(h.get_string_property,h,"com.lab126."..app,key)
    return ok and v or ""
end
local function eligible()
    if property("powerd","state")~="active" then return false,0 end
    if property("winmgr","epdcMode")~="Y8INV" or
        property("appmgrd","activeApp")~="com.lab126.booklet.reader" then return false,10 end
    if not property("yjr.annotations","getCurrentBookMetadata"):match('"cdeType"%s*:%s*"PDOC"') then
        return false,10
    end
    local sys="/sys/class/graphics/fb0/"
    for name,expected in pairs({name="hwtcon_v2",bits_per_pixel="8",stride="1872",
        virtual_size="1872,4960",pan="0,0",rotate="3"}) do
        local f=assert(io.open(sys..name,"rb"))
        local value=f:read("*l")
        f:close()
        if value~=expected then return false,15 end
    end
    return true
end

-- Read only 16 small strips on ordinary checks. Never hold an SSH connection.
local function likely(f)
    local hits=0
    for y=34,2400,150 do
        assert(f:seek("set",y*stride+320))
        local line=assert(f:read(1024))
        local _,n=line:gsub(white..white..white..gray,"")
        if n>=32 then hits=hits+1 end
        if hits>=2 then return true end
    end
    return false
end
local function frame(f)
    assert(f:seek("set",0))
    local a=assert(f:read(size))
    assert(#a==size)
    return a
end
local function inspect(f)
    if mode=="watch" and not likely(f) then return 5 end
    local a=frame(f)
    local rows,count=grid(a)
    if mode~="watch" then print("Matching grid pixels",count) end
    if count==0 or mode=="check" then return 5 end
    if mode~="watch" and mode~="apply" then return 5 end
    -- Require an unchanged screen before touching any pixels. Never erase ink.
    os.execute("sleep 1")
    if not eligible() or frame(f)~=a then return 4 end
    local changed=0
    for _,row in ipairs(rows) do
        assert(f:seek("set",row[1]))
        if f:read(stride)==row[2] then
            assert(f:seek("set",row[1]))
            assert(f:write(row[3]))
            changed=changed+1
        end
    end
    if changed>0 then
        assert(os.execute("eips -s w=1860,h=2480 -N 1 -w gck16 -f")==0)
        print("Rows refreshed",changed)
        return 30
    end
    return 5
end
local function cycle()
    local ok,delay=eligible()
    if not ok then
        if mode~="watch" then print("Skipped: requires active dark-mode PDOC and supported display") end
        return delay
    end
    local f=assert(io.open("/dev/fb0",mode=="check" and "rb" or "r+b"))
    f:setvbuf("no")
    local success,result=pcall(inspect,f)
    f:close()
    assert(success,result)
    return result
end
io.stdout:setvbuf("no")
local first=true
repeat
    local delay=cycle()
    if delay==0 then print("inactive"); break end
    if mode=="watch" then
        if not io.stdout:write(first and "ready\n" or ".\n") then break end
        first=false
    end
    if mode~="watch" then break end
    collectgarbage("collect")
    os.execute("sleep "..delay)
until false
h:close()

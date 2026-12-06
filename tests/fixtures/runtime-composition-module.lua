return function()
    local tuple = table.pack(1, nil, 3)
    local alias = {bytes = "x\0\255", note = "composition"}
    alias.self = alias
    return tuple, "\0\255", 9007199254740993, alias, alias
end

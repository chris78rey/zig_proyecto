const std = @import("std");

pub const SqlError = error{InvalidIdentifier};

/// Cita un identificador Oracle como identificador SQL. Rechaza vacío, NUL,
/// nombres sobre 30 bytes (compatibilidad 11gR2) y comillas dobles: Oracle no
/// las admite dentro de un identificador ni tiene forma de escaparlas.
pub fn quoteIdentifier(allocator: std.mem.Allocator, value: []const u8) (SqlError || std.mem.Allocator.Error)![]u8 {
    if (value.len == 0 or value.len > 30 or std.mem.indexOfAny(u8, value, "\x00\"") != null) {
        return error.InvalidIdentifier;
    }
    return std.fmt.allocPrint(allocator, "\"{s}\"", .{value});
}

/// Cita un literal SQL; se usa solo para el filtro de catálogo ALL_TABLES.
pub fn quoteLiteral(allocator: std.mem.Allocator, value: []const u8) (SqlError || std.mem.Allocator.Error)![]u8 {
    if (std.mem.indexOfScalar(u8, value, 0) != null) return error.InvalidIdentifier;
    const quote_count = std.mem.count(u8, value, "'");
    const result = try allocator.alloc(u8, value.len + quote_count + 2);
    result[0] = '\'';
    var out: usize = 1;
    for (value) |ch| {
        if (ch == '\'') {
            result[out] = '\'';
            out += 1;
        }
        result[out] = ch;
        out += 1;
    }
    result[out] = '\'';
    return result;
}

test "quoteIdentifier cita nombres válidos" {
    const quoted = try quoteIdentifier(std.testing.allocator, "SIS_ITEMS$1");
    defer std.testing.allocator.free(quoted);
    try std.testing.expectEqualStrings("\"SIS_ITEMS$1\"", quoted);
}

test "quoteIdentifier rechaza vacío, largo, NUL y comillas" {
    const allocator = std.testing.allocator;
    try std.testing.expectError(error.InvalidIdentifier, quoteIdentifier(allocator, ""));
    try std.testing.expectError(error.InvalidIdentifier, quoteIdentifier(allocator, "ABCDEFGHIJKLMNOPQRSTUVWXYZ01234"));
    try std.testing.expectError(error.InvalidIdentifier, quoteIdentifier(allocator, "A\x00B"));
    try std.testing.expectError(error.InvalidIdentifier, quoteIdentifier(allocator, "EMP\"X"));
    try std.testing.expectError(error.InvalidIdentifier, quoteIdentifier(allocator, "T\" WHERE 1=1 --"));
}

test "quoteLiteral duplica comillas simples y rechaza NUL" {
    const allocator = std.testing.allocator;
    const quoted = try quoteLiteral(allocator, "O'Brien' OR '1'='1");
    defer allocator.free(quoted);
    try std.testing.expectEqualStrings("'O''Brien'' OR ''1''=''1'", quoted);
    try std.testing.expectError(error.InvalidIdentifier, quoteLiteral(allocator, "a\x00b"));
}

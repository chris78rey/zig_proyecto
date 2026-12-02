//! Mensajes de salida del exportador que interpreta el servidor web
//! (`scripts/serve-web-probe.py`, expresiones en `scripts/export_protocol.py`).
//! Es un acuerdo entre dos lenguajes: cualquier cambio de formato debe
//! reflejarse en `protocol_fixture.txt` y en las expresiones de Python, o
//! fallará una de las dos pruebas.

const std = @import("std");

/// Línea de avance que el servidor usa para mostrar el progreso.
pub fn progressLine(buf: []u8, rows: u64, batch: u64, state: []const u8) std.fmt.BufPrintError![]u8 {
    return std.fmt.bufPrint(buf, "EXPORT_PROGRESS rows={d} batch={d} state={s}", .{ rows, batch, state });
}

/// Línea final de una exportación correcta; el servidor toma de aquí el
/// esquema, la tabla y el número de filas.
pub fn successLine(buf: []u8, schema: []const u8, table: []const u8, rows: u64, bytes: u64, limit: []const u8, elapsed_ms: f64) std.fmt.BufPrintError![]u8 {
    return std.fmt.bufPrint(
        buf,
        "Exportación real correcta: {s}.{s}, filas={d}, archivo=part-00001.parquet, bytes={d}, limite={s}, tiempo_ejecucion={d:.3} ms. Valores omitidos.",
        .{ schema, table, rows, bytes, limit, elapsed_ms },
    );
}

/// Líneas de la referencia compartida, sin comentarios ni líneas vacías.
fn fixtureLines(comptime max: usize) [max][]const u8 {
    var lines: [max][]const u8 = undefined;
    var count: usize = 0;
    var it = std.mem.splitScalar(u8, @embedFile("protocol_fixture.txt"), '\n');
    while (it.next()) |raw| {
        const line = std.mem.trimEnd(u8, raw, "\r");
        if (line.len == 0 or line[0] == '#') continue;
        lines[count] = line;
        count += 1;
    }
    return lines;
}

test "el exportador produce exactamente las líneas de la referencia" {
    const expected = fixtureLines(4);
    var buf: [512]u8 = undefined;
    try std.testing.expectEqualStrings(expected[0], try progressLine(&buf, 1000, 1, "reading"));
    try std.testing.expectEqualStrings(expected[1], try progressLine(&buf, 9938, 10, "completed"));
    try std.testing.expectEqualStrings(expected[2], try successLine(&buf, "SIS", "ITEMS", 9938, 1234567, "todos", 4321.5));
}

test "los estados de exportación caben en la expresión del servidor ([a-z_]+)" {
    const ExportState = @import("models").types.ExportState;
    inline for (@typeInfo(ExportState).@"enum".field_names) |name| {
        for (name) |char| {
            try std.testing.expect(std.ascii.isLower(char) or char == '_');
        }
    }
}

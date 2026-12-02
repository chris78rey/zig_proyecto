const std = @import("std");

pub const Endpoint = union(enum) {
    sid: []const u8,
    service_name: []const u8,
};

/// Filtro de igualdad textual opcional para sondeos de una tabla.
pub const Filter = struct {
    column: []const u8,
    value: []const u8,
};

/// El usuario y la contraseña los aporta la capa de configuración. Este tipo
/// no los imprime ni conserva una copia después de crear la conexión.
pub const Config = struct {
    username: []const u8,
    password: []const u8,
    host: []const u8,
    port: u16 = 1521,
    endpoint: Endpoint = .{ .sid = "prdsgh2" },
    fetch_array_size: u32 = 10_000,
    /// Límite opcional para sondeos seguros; null permite leer la tabla completa.
    max_rows: ?u32 = null,
    oracle_client_lib_dir: ?[]const u8 = null,
    filter: ?Filter = null,

    pub fn validate(self: Config) error{InvalidArgument}!void {
        if (self.username.len == 0 or self.password.len == 0 or self.port == 0) {
            return error.InvalidArgument;
        }
        if (self.username.len > std.math.maxInt(u32) or self.password.len > std.math.maxInt(u32)) return error.InvalidArgument;
        if (std.mem.indexOfScalar(u8, self.username, 0) != null or std.mem.indexOfScalar(u8, self.password, 0) != null) return error.InvalidArgument;
        if (self.fetch_array_size == 0 or self.fetch_array_size > 50_000) {
            return error.InvalidArgument;
        }
        if (self.max_rows) |limit| {
            if (limit == 0 or limit > 50_000) return error.InvalidArgument;
        }
        if (self.filter) |filter| {
            if (filter.column.len == 0 or filter.column.len > 30 or filter.value.len == 0) return error.InvalidArgument;
            if (std.mem.indexOfScalar(u8, filter.value, 0) != null) return error.InvalidArgument;
        }
        if (!validHost(self.host)) return error.InvalidArgument;
        switch (self.endpoint) {
            .sid => |value| if (!validDescriptorPart(value)) return error.InvalidArgument,
            .service_name => |value| if (!validDescriptorPart(value)) return error.InvalidArgument,
        }
    }

    pub fn connectDescriptor(self: Config, allocator: std.mem.Allocator) (std.mem.Allocator.Error || error{InvalidArgument})![]u8 {
        try self.validate();
        return switch (self.endpoint) {
            .sid => |sid| std.fmt.allocPrint(
                allocator,
                "(DESCRIPTION=(ADDRESS=(PROTOCOL=TCP)(HOST={s})(PORT={d}))(CONNECT_DATA=(SERVER=DEDICATED)(SID={s})))",
                .{ self.host, self.port, sid },
            ),
            .service_name => |name| std.fmt.allocPrint(
                allocator,
                "(DESCRIPTION=(ADDRESS=(PROTOCOL=TCP)(HOST={s})(PORT={d}))(CONNECT_DATA=(SERVER=DEDICATED)(SERVICE_NAME={s})))",
                .{ self.host, self.port, name },
            ),
        };
    }
};

fn validHost(value: []const u8) bool {
    if (value.len == 0) return false;
    for (value) |ch| {
        if (!std.ascii.isAlphanumeric(ch) and ch != '.' and ch != '-' and ch != ':') return false;
    }
    return true;
}

fn validDescriptorPart(value: []const u8) bool {
    if (value.len == 0) return false;
    for (value) |ch| {
        if (!std.ascii.isAlphanumeric(ch) and ch != '.' and ch != '-' and ch != '_' and ch != '$' and ch != '#') return false;
    }
    return true;
}

const valid_config = Config{ .username = "lector", .password = "secreto", .host = "oracle.example.local" };

test "validate acepta una configuración mínima" {
    try valid_config.validate();
}

test "validate rechaza credenciales, host y límites inválidos" {
    var cfg = valid_config;
    cfg.password = "";
    try std.testing.expectError(error.InvalidArgument, cfg.validate());
    cfg = valid_config;
    cfg.host = "host)(PORT=1";
    try std.testing.expectError(error.InvalidArgument, cfg.validate());
    cfg = valid_config;
    cfg.endpoint = .{ .sid = "ORCL)(X=1" };
    try std.testing.expectError(error.InvalidArgument, cfg.validate());
    cfg = valid_config;
    cfg.fetch_array_size = 0;
    try std.testing.expectError(error.InvalidArgument, cfg.validate());
    cfg = valid_config;
    cfg.fetch_array_size = 50_001;
    try std.testing.expectError(error.InvalidArgument, cfg.validate());
    cfg = valid_config;
    cfg.max_rows = 0;
    try std.testing.expectError(error.InvalidArgument, cfg.validate());
    cfg = valid_config;
    cfg.filter = .{ .column = "TIPO", .value = "" };
    try std.testing.expectError(error.InvalidArgument, cfg.validate());
}

test "connectDescriptor arma el descriptor con SID o servicio" {
    const allocator = std.testing.allocator;
    var cfg = valid_config;
    cfg.endpoint = .{ .sid = "ORCL" };
    const by_sid = try cfg.connectDescriptor(allocator);
    defer allocator.free(by_sid);
    try std.testing.expectEqualStrings("(DESCRIPTION=(ADDRESS=(PROTOCOL=TCP)(HOST=oracle.example.local)(PORT=1521))(CONNECT_DATA=(SERVER=DEDICATED)(SID=ORCL)))", by_sid);
    cfg.endpoint = .{ .service_name = "svc.example" };
    const by_service = try cfg.connectDescriptor(allocator);
    defer allocator.free(by_service);
    try std.testing.expect(std.mem.indexOf(u8, by_service, "(SERVICE_NAME=svc.example)") != null);
}

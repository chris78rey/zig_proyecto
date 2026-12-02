const std = @import("std");
const oracle = @import("oracle");
const models = @import("models");
const parquet = @import("parquet");
const runner = @import("export").runner;
const protocol = @import("export").protocol;

var stop_requested = std.atomic.Value(bool).init(false);

fn handleStopSignal(_: std.posix.SIG) callconv(.c) void {
    stop_requested.store(true, .seq_cst);
}

fn stopRequested(_: *anyopaque) bool {
    return stop_requested.load(.seq_cst);
}

/// Ctrl-C y SIGTERM cancelan la exportación de forma ordenada para que el
/// runner aborte el destino y no quede un `.partial` huérfano.
fn installStopHandlers() void {
    const action = std.posix.Sigaction{
        .handler = .{ .handler = handleStopSignal },
        .mask = std.posix.sigemptyset(),
        .flags = std.posix.SA.RESTART,
    };
    std.posix.sigaction(.INT, &action, null);
    std.posix.sigaction(.TERM, &action, null);
}
const ProgressContext = struct { enabled: bool };
fn publish(pointer: *anyopaque, event: runner.Event) void {
    const context: *ProgressContext = @ptrCast(@alignCast(pointer));
    if (!context.enabled) return;
    var buf: [160]u8 = undefined;
    const line = protocol.progressLine(&buf, event.rows_processed, event.current_batch, @tagName(event.state)) catch return;
    std.debug.print("{s}\n", .{line});
}

pub fn main(init: std.process.Init) !void {
    const started = std.Io.Clock.awake.now(init.io);
    const username = init.environ_map.get("ORACLE_USER") orelse return missingCredentials();
    const password = init.environ_map.get("ORACLE_PASSWORD") orelse return missingCredentials();
    const host = init.environ_map.get("ORACLE_HOST") orelse return missingOracleConfig();
    const sid = init.environ_map.get("ORACLE_SID") orelse return missingOracleConfig();
    const directory = init.environ_map.get("PARQUET_OUTPUT_DIR") orelse {
        std.debug.print("Falta PARQUET_OUTPUT_DIR; indica un directorio local de salida.\n", .{});
        return error.MissingOutputDirectory;
    };
    if (username.len == 0 or password.len == 0 or directory.len == 0) return missingCredentials();

    const fetch_size = if (init.environ_map.get("ORACLE_FETCH_ARRAY_SIZE")) |raw|
        std.fmt.parseInt(u32, raw, 10) catch return error.InvalidFetchArraySize
    else
        1_000;
    const max_rows: ?u32 = if (init.environ_map.get("ORACLE_MAX_ROWS")) |raw|
        (if (std.ascii.eqlIgnoreCase(raw, "all")) null else std.fmt.parseInt(u32, raw, 10) catch return error.InvalidRowLimit)
    else
        1_000;
    const filter_column = init.environ_map.get("ORACLE_FILTER_COLUMN");
    const filter: ?oracle.config.Filter = if (filter_column) |column| blk: {
        const value = init.environ_map.get("ORACLE_FILTER_VALUE") orelse return error.InvalidOracleFilter;
        break :blk .{ .column = column, .value = value };
    } else if (init.environ_map.get("ORACLE_FILTER_VALUE") != null) return error.InvalidOracleFilter else null;
    const port = if (init.environ_map.get("ORACLE_PORT")) |raw|
        std.fmt.parseInt(u16, raw, 10) catch return error.InvalidOraclePort
    else
        1521;
    const config = oracle.config.Config{
        .username = username,
        .password = password,
        .host = host,
        .port = port,
        .endpoint = .{ .sid = sid },
        .fetch_array_size = fetch_size,
        .max_rows = max_rows,
        .filter = filter,
    };
    var connect_diagnostic = oracle.source.OracleDiagnostic{};
    const connection = oracle.source.OracleSource.connectWithDiagnostic(init.gpa, config, &connect_diagnostic) catch |err| {
        if (connect_diagnostic.message().len > 0) {
            std.debug.print("Falló la conexión Oracle ({s}): {s}. No se inició la exportación.\n", .{ @errorName(err), connect_diagnostic.message() });
        } else {
            std.debug.print("Falló la conexión Oracle ({s}); no se inició la exportación.\n", .{@errorName(err)});
        }
        return error.OracleConnectionFailed;
    };
    defer connection.destroy();

    var destination = parquet.ParquetDestination.init(init.gpa, .{ .directory = directory, .row_group_rows = 8_192 });
    defer destination.deinit();
    var cancel_context: u8 = 0;
    var observer_context = ProgressContext{ .enabled = std.mem.eql(u8, init.environ_map.get("EXPORT_PROGRESS") orelse "0", "1") };
    installStopHandlers();
    const cancellation = models.interfaces.Cancellation{ .context = &cancel_context, .is_cancelled_fn = stopRequested };
    const observer = runner.Observer{ .context = &observer_context, .publish_fn = publish };
    const table = models.types.TableRef{
        .schema = init.environ_map.get("ORACLE_SCHEMA") orelse "TABLEAU",
        .table = init.environ_map.get("ORACLE_TABLE") orelse "ANALISISLABORATORIO",
    };
    const event = runner.run(connection.asSource(), destination.asDestination(), table, cancellation, .{}, observer) catch |err| {
        const diagnostic = connection.lastDiagnostic();
        if (err == error.Cancelled) {
            std.debug.print("Exportación cancelada; se retiró la salida parcial.\n", .{});
        } else if (err == error.DestinationFailure and destination.lastError().len > 0) {
            std.debug.print("Falló la escritura Parquet: {s}. No se publicaron partes completas.\n", .{destination.lastError()});
        } else if (diagnostic.code) |code| {
            std.debug.print("Falló la exportación ({s}, código Oracle={d}): {s}. No se publicaron partes completas.\n", .{ @errorName(err), code, diagnostic.message() });
        } else if (diagnostic.unsupported_oracle_type) |oracle_type| {
            std.debug.print("Tipo Oracle no soportado ({d}); no se publicaron partes completas.\n", .{oracle_type});
        } else {
            std.debug.print("Falló la exportación Oracle → Parquet ({s}). No se publicaron partes completas.\n", .{@errorName(err)});
        }
        return error.OracleParquetExportFailed;
    };
    const elapsed_ns = started.durationTo(std.Io.Clock.awake.now(init.io)).nanoseconds;
    const elapsed_ms = @as(f64, @floatFromInt(elapsed_ns)) / @as(f64, @floatFromInt(std.time.ns_per_ms));
    const limit_label = if (max_rows) |limit| try std.fmt.allocPrint(init.gpa, "{d}", .{limit}) else "todos";
    defer if (max_rows != null) init.gpa.free(limit_label);
    var buf: [512]u8 = undefined;
    const line = try protocol.successLine(&buf, table.schema, table.table, event.rows_processed, destination.bytes_written, limit_label, elapsed_ms);
    std.debug.print("{s}\n", .{line});
}

fn missingCredentials() error{MissingCredentials} {
    std.debug.print("Faltan ORACLE_USER y ORACLE_PASSWORD en el entorno local.\n", .{});
    return error.MissingCredentials;
}

fn missingOracleConfig() error{MissingOracleConfig} {
    std.debug.print("Faltan ORACLE_HOST y ORACLE_SID en el entorno local.\n", .{});
    return error.MissingOracleConfig;
}

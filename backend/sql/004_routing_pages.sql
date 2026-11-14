-- Immutable, bounded runtime pages. Installation is an explicit admin action.
CREATE TABLE IF NOT EXISTS region_routing_models (
    region_id VARCHAR(80) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    version_id CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    model_version INT NOT NULL,
    ready BOOLEAN NOT NULL DEFAULT FALSE,
    metadata_bytes BLOB NOT NULL,
    metadata_sha256 CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    created_at TIMESTAMP(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    PRIMARY KEY (region_id, version_id, model_version),
    FOREIGN KEY (region_id, version_id) REFERENCES region_versions(region_id, version_id) ON DELETE CASCADE
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS region_routing_pages (
    region_id VARCHAR(80) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    version_id CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    model_version INT NOT NULL,
    kind VARCHAR(16) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    page_id BIGINT UNSIGNED NOT NULL,
    payload_bytes INT UNSIGNED NOT NULL,
    sha256 CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    payload MEDIUMBLOB NOT NULL,
    PRIMARY KEY (region_id, version_id, model_version, kind, page_id),
    FOREIGN KEY (region_id, version_id, model_version) REFERENCES region_routing_models(region_id, version_id, model_version) ON DELETE CASCADE
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS region_routing_cells (
    region_id VARCHAR(80) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    version_id CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    model_version INT NOT NULL,
    cell_x INT NOT NULL,
    cell_y INT NOT NULL,
    page_no INT UNSIGNED NOT NULL,
    page_id BIGINT UNSIGNED NOT NULL,
    PRIMARY KEY (region_id, version_id, model_version, cell_x, cell_y, page_no),
    FOREIGN KEY (region_id, version_id, model_version) REFERENCES region_routing_models(region_id, version_id, model_version) ON DELETE CASCADE
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS region_routing_edges (
    region_id VARCHAR(80) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    version_id CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    model_version INT NOT NULL,
    source_id_sha256 CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    source_id VARBINARY(1024) NOT NULL,
    edge_id BIGINT UNSIGNED NOT NULL,
    page_id BIGINT UNSIGNED NOT NULL,
    PRIMARY KEY (region_id, version_id, model_version, source_id_sha256),
    FOREIGN KEY (region_id, version_id, model_version) REFERENCES region_routing_models(region_id, version_id, model_version) ON DELETE CASCADE
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS region_routing_cell_headers (
    region_id VARCHAR(80) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    version_id CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    model_version INT NOT NULL,
    cell_x INT NOT NULL,
    cell_y INT NOT NULL,
    page_count INT UNSIGNED NOT NULL,
    PRIMARY KEY (region_id, version_id, model_version, cell_x, cell_y),
    FOREIGN KEY (region_id, version_id, model_version) REFERENCES region_routing_models(region_id, version_id, model_version) ON DELETE CASCADE
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS region_routing_facilities (
    region_id VARCHAR(80) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    version_id CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    model_version INT NOT NULL,
    source_id_sha256 CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    payload_bytes INT UNSIGNED NOT NULL,
    sha256 CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    payload MEDIUMBLOB NOT NULL,
    PRIMARY KEY (region_id, version_id, model_version, source_id_sha256),
    FOREIGN KEY (region_id, version_id, model_version) REFERENCES region_routing_models(region_id, version_id, model_version) ON DELETE CASCADE
) ENGINE=InnoDB;

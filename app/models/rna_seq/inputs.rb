require "csv"

module RnaSeq
  # Quick checks on an uploaded count matrix and sample sheet, so the web pages
  # can offer the right choices and reject obvious mistakes. The R script still
  # validates everything in full when the job runs.
  class Inputs
    class Invalid < StandardError; end

    MAX_FILE_BYTES = 200.megabytes
    MIN_SAMPLES = 4
    MIN_REPLICATES = 2
    # Matches DEFAULT_CONFIG$sample_column in lib/scripts/rnaseq/R/validate.R.
    SAMPLE_COLUMN = "sample".freeze
    COUNT_ROWS_CHECKED = 1000
    # Matches DEFAULT_CONFIG$prefilter$min_count in lib/scripts/rnaseq/R/validate.R.
    PREFILTER_MIN_COUNT = 10
    LIST_LIMIT = 5

    # Matches lib/scripts/rnaseq/enrichment.py: required and optional columns.
    ANNOTATION_COLUMNS = %w[gene_id term].freeze
    ANNOTATION_DEFAULT_SOURCE = "annotation".freeze

    attr_reader :sample_ids, :metadata_columns, :metadata_rows, :annotation_summary, :info_columns, :gene_id_column

    # annotations_path is optional: a gene annotation table for functional enrichment.
    #
    # The sample sheet decides which count matrix columns are samples; every
    # other column (gene ID, chromosome, start, symbol, ...) is gene
    # information. With one such column it holds the gene IDs. With several,
    # the user picks the gene ID column (gene_id_column); until then
    # gene_id_column_needed? is true and the annotation table is not checked,
    # because its IDs can only be matched against a chosen column.
    def initialize(counts_path, metadata_path, annotations_path = nil, gene_id_column: nil)
      @counts_path = Pathname.new(counts_path)
      @metadata_path = Pathname.new(metadata_path)
      # The sample sheet is read first because it says which count columns are samples.
      check_size(@counts_path, "count matrix")
      inspect_metadata
      inspect_counts
      choose_gene_id_column(gene_id_column)
      inspect_annotations(Pathname.new(annotations_path)) if annotations_path && @gene_id_column
    end

    # Whether the user still has to choose which column holds the gene IDs.
    def gene_id_column_needed?
      @gene_id_column.nil?
    end

    # Whether the file must be rewritten as gene_id + sample columns before
    # the analysis reads it (write_canonical_counts): it has columns besides
    # the gene IDs and samples, or the gene IDs are not the first column.
    def canonical_rewrite_needed?
      @info_columns.length > 1 || @info_indexes.first != 0
    end

    # The info columns that are not the chosen gene ID column.
    def ignored_columns
      @info_columns - [@gene_id_column]
    end

    # For choosing the gene ID column, one entry per info column, in file
    # order: { "name", "examples" (first values), "distinct", "rows", "blank",
    # "unique" (every value present and different) }. Reads the whole file.
    def info_column_summaries
      @info_column_summaries ||= begin
        values = @info_indexes.map { [] }
        each_count_row { |fields| @info_indexes.each_with_index { |index, position| values[position] << fields[index].to_s } }
        @info_columns.each_with_index.map do |name, position|
          column = values[position]
          blank = column.count(&:empty?)
          distinct = column.uniq.length
          { "name" => name, "examples" => column.first(3), "distinct" => distinct, "rows" => column.length,
            "blank" => blank, "unique" => blank.zero? && distinct == column.length }
        end
      end
    end

    # Writes the gene IDs and sample columns, in file order, as a
    # tab-separated table headed gene_id: the only shape the analysis reads.
    def write_canonical_counts(path)
      raise ArgumentError, "Choose the gene ID column first." unless @gene_id_column

      id_index = @info_indexes[@info_columns.index(@gene_id_column)]
      File.open(path, "w") do |file|
        file.puts(["gene_id", *@sample_ids].join("\t"))
        each_count_row { |fields| file.puts([fields[id_index], *fields.values_at(*@sample_indexes)].join("\t")) }
      end
    end

    # Columns a user can compare on or use as covariates.
    def condition_columns
      metadata_columns - [SAMPLE_COLUMN]
    end

    # { level => number of samples }, in first-seen order.
    def levels(column)
      return {} unless condition_columns.include?(column)

      metadata_rows.each_with_object(Hash.new(0)) { |row, counts| counts[row[column]] += 1 }
    end

    # { [value of each column] => number of samples } for the samples whose
    # values are among filter's ({ column => allowed values }).
    def group_counts(columns, filter = {})
      metadata_rows
        .select { |row| filter.all? { |column, allowed| allowed.include?(row[column]) } }
        .map { |row| row.values_at(*columns) }
        .tally
    end

    def levels_by_column
      condition_columns.index_with { |column| levels(column) }
    end

    # Whether some value of `within` (such as one time point) has samples with
    # two or more different values of `column` (such as two conditions).
    def varies_within?(column, within)
      return false if column == within || !condition_columns.include?(column) || !condition_columns.include?(within)

      group_counts([within, column]).keys.group_by(&:first).any? { |_value, pairs| pairs.length > 1 }
    end

    # { column => [other columns that vary within it] }, for the configure form.
    def columns_varying_within
      condition_columns.index_with do |within|
        condition_columns.select { |column| varies_within?(column, within) }
      end
    end

    # How many genes pass the low-count prefilter of deseq2_analysis.R
    # (prefilter_genes in lib/scripts/rnaseq/R/validate.R, default settings):
    # at least min_count reads in at least min_samples of the given samples.
    # Reads the whole count matrix.
    def genes_passing_prefilter(samples, min_samples, min_count: PREFILTER_MIN_COUNT)
      columns = samples.filter_map { |sample| @sample_ids.index(sample) }.map { |index| @sample_indexes[index] }
      passing = 0
      each_count_row do |fields|
        passing += 1 if columns.count { |column| fields[column].to_i >= min_count } >= min_samples
      end
      passing
    end

    def self.delimiter_for(path)
      File.extname(path.to_s).downcase == ".csv" ? "," : "\t"
    end

    private

    def inspect_counts
      check_size(@counts_path, "count matrix")
      delimiter = self.class.delimiter_for(@counts_path)
      header = nil
      row_number = 0
      File.foreach(@counts_path, encoding: "bom|utf-8") do |line|
        line = line.chomp.delete_suffix("\r")
        next if line.strip.empty?

        fields = line.split(delimiter, -1).map { |field| unquote(field) }
        if header.nil?
          header = fields
          next
        end
        row_number += 1
        # Matrices written by R's write.csv omit the gene ID header; the R
        # script accepts them too (read_delimited in lib/scripts/rnaseq/R/io.R).
        header = [""] + header if row_number == 1 && fields.length == header.length + 1
        split_columns(header) if row_number == 1
        check_count_row(fields, header.length, row_number)
        break if row_number >= COUNT_ROWS_CHECKED
      end

      raise Invalid, "The count matrix is empty." if header.nil?
      raise Invalid, "The count matrix has a header row but no genes." if row_number.zero?
    rescue ArgumentError, Encoding::InvalidByteSequenceError
      raise Invalid, "The count matrix is not a readable text file. Please upload a tab-separated (.tsv/.txt) or comma-separated (.csv) file."
    end

    # Sample columns are the header names the sample sheet lists; the rest
    # are gene information.
    def split_columns(header)
      @header = header
      listed = @metadata_rows.map { |row| row[SAMPLE_COLUMN] }.to_set
      @sample_indexes = header.each_index.select { |index| listed.include?(header[index]) }
      @info_indexes = header.each_index.to_a - @sample_indexes
      @sample_ids = header.values_at(*@sample_indexes)
      @info_columns = header.values_at(*@info_indexes)

      duplicates = duplicates_in(@sample_ids)
      raise Invalid, "The count matrix has duplicate sample columns: #{preview(duplicates)}." if duplicates.any?
      # Mismatched names explain too few samples better than the count does.
      check_samples_match
      if @info_columns.empty?
        raise Invalid, "The count matrix needs a column of gene IDs besides the sample columns. Every column is listed as a sample in the sample sheet."
      end
      if @sample_ids.length < MIN_SAMPLES
        raise Invalid, "The count matrix needs at least #{MIN_SAMPLES} sample columns after the gene ID column; it has #{@sample_ids.length} " \
                       "named in the sample sheet."
      end
    end

    def check_count_row(fields, width, row_number)
      if fields.length != width
        raise Invalid, "Row #{row_number + 1} of the count matrix has #{fields.length} columns, but the header has #{width}."
      end

      bad = fields.values_at(*@sample_indexes).find { |value| !value.match?(/\A\d+\z/) }
      return unless bad

      raise Invalid, "The count matrix must contain raw, non-negative whole-number counts. " \
                     "Row #{row_number + 1} (gene #{fields.first.inspect}) contains #{bad.inspect}. " \
                     "Normalized values or estimated counts (for example from Salmon or kallisto) are not supported."
    end

    def inspect_metadata
      check_size(@metadata_path, "sample sheet")
      table = CSV.read(@metadata_path, col_sep: self.class.delimiter_for(@metadata_path),
                                       headers: true, encoding: "bom|utf-8", skip_blanks: true)
      @metadata_columns = table.headers.map { |header| header.to_s.strip }
      raise Invalid, "The sample sheet is empty." if @metadata_columns.empty?
      raise Invalid, "The sample sheet needs a column named \"#{SAMPLE_COLUMN}\" listing the sample names. Its columns are: #{preview(@metadata_columns)}." unless @metadata_columns.include?(SAMPLE_COLUMN)
      raise Invalid, "The sample sheet has a blank column name." if @metadata_columns.any?(&:blank?)

      duplicates = duplicates_in(@metadata_columns)
      raise Invalid, "The sample sheet has duplicate column names: #{preview(duplicates)}." if duplicates.any?
      raise Invalid, "The sample sheet needs at least one column besides \"#{SAMPLE_COLUMN}\", such as \"condition\"." if condition_columns.empty?

      @metadata_rows = table.map { |row| @metadata_columns.zip(row.fields.map { |value| value.to_s.strip }).to_h }
      raise Invalid, "The sample sheet has no samples." if @metadata_rows.empty?

      blank = @metadata_rows.find { |row| row.values.any?(&:blank?) }
      raise Invalid, "The sample sheet has an empty value for sample #{blank[SAMPLE_COLUMN].presence&.inspect || '(blank)'}. Every sample needs a value in every column." if blank

      duplicates = duplicates_in(@metadata_rows.map { |row| row[SAMPLE_COLUMN] })
      raise Invalid, "The sample sheet lists these samples more than once: #{preview(duplicates)}." if duplicates.any?
    rescue CSV::MalformedCSVError => e
      raise Invalid, "The sample sheet could not be read: #{e.message}"
    rescue ArgumentError, Encoding::InvalidByteSequenceError
      raise Invalid, "The sample sheet is not a readable text file. Please upload a tab-separated (.tsv/.txt) or comma-separated (.csv) file."
    end

    # Every gene ID in the count matrix (the gene ID column), read in full.
    def count_gene_ids
      index = @info_indexes[@info_columns.index(@gene_id_column)]
      ids = Set.new
      each_count_row { |fields| ids << fields[index].to_s }
      ids
    end

    def inspect_annotations(path)
      check_size(path, "annotation table")
      table = CSV.read(path, col_sep: self.class.delimiter_for(path), headers: true, encoding: "bom|utf-8", skip_blanks: true)
      columns = table.headers.map { |header| header.to_s.strip.downcase }
      missing = ANNOTATION_COLUMNS - columns
      if missing.any?
        raise Invalid, "The annotation table needs columns named #{ANNOTATION_COLUMNS.map(&:inspect).join(' and ')} " \
                       "(missing: #{missing.join(', ')}). Its columns are: #{preview(columns)}."
      end

      gene_index, term_index, source_index = columns.index("gene_id"), columns.index("term"), columns.index("source")
      rows = table.map(&:fields).map { |fields| fields.map { |value| value.to_s.strip } }
        .select { |fields| fields[gene_index].present? && fields[term_index].present? }
      raise Invalid, "The annotation table has no rows with both a gene_id and a term." if rows.empty?

      annotated = rows.map { |fields| fields[gene_index] }.uniq
      counted = count_gene_ids
      matched = annotated.count { |gene| counted.include?(gene) }
      if matched.zero?
        raise Invalid, "None of the annotation table's gene IDs appear in the count matrix (for example #{preview(annotated)}; " \
                       "the count matrix has #{preview(counted.first(LIST_LIMIT))}). The IDs must match exactly."
      end

      sources = rows.map { |fields| source_index && fields[source_index].presence || ANNOTATION_DEFAULT_SOURCE }.uniq
      @annotation_summary = { "rows" => rows.length, "genes_matched" => matched, "genes_in_counts" => counted.size,
                              "sources" => sources }
    rescue CSV::MalformedCSVError => e
      raise Invalid, "The annotation table could not be read: #{e.message}"
    rescue ArgumentError, Encoding::InvalidByteSequenceError
      raise Invalid, "The annotation table is not a readable text file. Please upload a tab-separated (.tsv/.txt) or comma-separated (.csv) file."
    end

    # Every sample in the sample sheet needs a count column. Count columns the
    # sheet does not list are gene information or samples left out on purpose.
    def check_samples_match
      extra = @metadata_rows.map { |row| row[SAMPLE_COLUMN] } - @sample_ids
      return if extra.empty?

      raise Invalid, "The sample names must match exactly between the two files. Samples in the sample sheet but not the " \
                     "count matrix: #{preview(extra)}. The count matrix columns not in the sample sheet are: #{preview(@info_columns)}."
    end

    # One info column holds the gene IDs. Several need the user's choice,
    # which must name an info column whose values are all present and different.
    def choose_gene_id_column(chosen)
      if chosen.blank?
        @gene_id_column = @info_columns.first if @info_columns.length == 1
        return
      end

      unless @info_columns.include?(chosen)
        raise Invalid, "The count matrix has no column named #{chosen.inspect} besides the samples. Its other columns are: #{preview(@info_columns)}."
      end

      summary = info_column_summaries.find { |column| column["name"] == chosen }
      unless summary["unique"]
        problem = summary["blank"].positive? ? "#{summary['blank']} rows have no value" : "values repeat, for example #{preview(repeated_values(chosen))}"
        raise Invalid, "The column #{chosen.inspect} cannot be the gene IDs: every gene needs its own ID, but #{problem}."
      end
      @gene_id_column = chosen
    end

    def repeated_values(column)
      index = @info_indexes[@info_columns.index(column)]
      values = []
      each_count_row { |fields| values << fields[index].to_s }
      duplicates_in(values.reject(&:empty?))
    end

    # Yields each data row's fields, unquoted. A file whose header lacks the
    # gene ID column name (R's write.csv) has one more field than its header
    # names; split_columns already gave that column the blank name.
    def each_count_row
      delimiter = self.class.delimiter_for(@counts_path)
      header_seen = false
      File.foreach(@counts_path, encoding: "bom|utf-8") do |line|
        next if line.strip.empty?

        unless header_seen
          header_seen = true
          next
        end
        yield line.chomp.delete_suffix("\r").split(delimiter, -1).map { |field| unquote(field) }
      end
    end

    def check_size(path, label)
      raise Invalid, "Please upload a #{label}." unless path.file?
      raise Invalid, "The #{label} is empty." if path.size.zero?
      raise Invalid, "The #{label} is larger than #{MAX_FILE_BYTES / 1.megabyte} MB." if path.size > MAX_FILE_BYTES
    end

    def unquote(field)
      field.strip.delete_prefix('"').delete_suffix('"')
    end

    def duplicates_in(values)
      values.tally.select { |_value, count| count > 1 }.keys
    end

    def preview(values)
      shown = values.first(LIST_LIMIT).map(&:inspect).join(", ")
      values.length > LIST_LIMIT ? "#{shown} and #{values.length - LIST_LIMIT} more" : shown
    end
  end
end

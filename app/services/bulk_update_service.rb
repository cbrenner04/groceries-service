# frozen_string_literal: true

# service object for list item bulk updates
# rubocop:disable-next Metrics/ClassLength
class BulkUpdateService
  def initialize(params, item_params, current_user)
    @params = normalize_params(params)
    @item_params = normalize_params(item_params)
    @current_user = current_user
  end

  def show_body
    {
      items: items_with_fields,
      list: list,
      lists: lists,
      list_users: UsersListsService.list_users(list.id),
      list_item_configuration: list.list_item_configuration,
      categories: list.categories.order(:name).pluck(:name),
      list_item_field_configurations:
        list.list_item_configuration&.list_item_field_configurations&.not_archived&.order(:position) || []
    }
  end

  def execute
    ListItem.transaction do
      validate_operation_params
      update_current_items if should_update_current_items?
      create_new_items if should_create_new_items?
      archive_original_items if should_archive_items?
    end
  end

  def items
    @items ||= fetch_items
  end

  private

  def validate_operation_params
    return unless copy_or_move_requested?

    return if new_list_name?

    unless existing_list_id?
      raise ArgumentError, "Either new_list_name or existing_list_id must be provided when copying or moving items"
    end

    existing_target_list
  end

  def existing_target_list
    @existing_target_list ||= lists.find { |candidate| candidate.id == existing_list_id } ||
                              raise(ArgumentError, "Choose a writable list with a compatible template")
  end

  def update_current_items
    return unless update_current_items? && list.list_item_configuration_id && fields_to_update.present?

    fields_to_update.each do |field_update|
      apply_field_update(field_update)
    end
  end

  def apply_field_update(field_update)
    if field_update[:label] == "category"
      apply_category_update(field_update)
      return
    end

    field_config = list_item_field_configuration_for(field_update[:label])
    return unless field_config

    list.list_items.where(id: update_item_ids(field_update)).find_each do |item|
      upsert_item_field(item, field_config, field_update[:data])
    end
  end

  def apply_category_update(field_update)
    value = field_update[:data].presence
    list.list_items.where(id: update_item_ids(field_update)).find_each { |item| item.update!(category: value) }
  end

  def list_item_field_configuration_for(label)
    list.list_item_configuration.list_item_field_configurations.not_archived.find_by(label:)
  end

  def update_item_ids(field_update)
    Array(field_update[:item_ids]).map(&:to_s)
  end

  def upsert_item_field(item, field_config, data)
    existing_field = item.list_item_fields.find_by(list_item_field_configuration: field_config)

    if data.blank?
      # Clear the field by deleting it or setting data to nil
      existing_field&.destroy
    elsif existing_field
      existing_field.update!(data: data)
    else
      item.list_item_fields.create!(data: data, user: @current_user,
                                    list_item_field_configuration: field_config)
    end
  end

  def create_new_items
    target_list_id = determine_target_list_id
    items_with_fields.each do |item_data|
      create_new_item_with_fields(item_data, target_list_id)
    end
  end

  def create_new_item_with_fields(item_data, target_list_id)
    new_item = ListItem.create!(list_id: target_list_id, user: @current_user, category: item_data[:category])

    item_data[:fields].each do |field_data|
      data = determine_field_data(field_data, fields_to_update)
      next if data.blank?

      new_item.list_item_fields.create!(
        data: data,
        user: @current_user,
        list_item_field_configuration_id: target_field_id(field_data)
      )
    end
  end

  def target_field_id(field)
    return field[:list_item_field_configuration_id] if new_list_name?

    target_id = existing_target_list.list_item_configuration_id
    return field[:list_item_field_configuration_id] if target_id == list.list_item_configuration_id

    @target_field_ids ||= ListItemFieldConfiguration.not_archived
                                                    .where(list_item_configuration_id: target_id)
                                                    .pluck(:label, :id).to_h
    @target_field_ids.fetch(field[:label]) { raise ArgumentError, "A stored field has no matching destination field" }
  end

  def determine_field_data(field_data, fields_to_update)
    original_data = field_data[:data]
    return original_data if fields_to_update.blank?

    # Look for a matching update by label and check if this item is in the item_ids
    list_item_id = field_data[:list_item_id].to_s
    matching_update = fields_to_update.find do |update|
      update_item_ids = Array(update[:item_ids]).map(&:to_s)
      update[:label] == field_data[:label] && update_item_ids.include?(list_item_id)
    end

    # If there's a matching update, use its data
    # For copy operations, if the update data is blank, preserve the original data
    # For update operations, blank data means clear the field
    return original_data unless matching_update

    matching_update[:data].presence || original_data
  end

  def determine_target_list_id
    if new_list_name?
      create_new_list
    else
      existing_target_list.id
    end
  end

  def create_new_list
    new_list = List.create!(
      name: new_list_name,
      owner: @current_user,
      list_item_configuration_id: list.list_item_configuration_id
    )
    UsersList.create!(user: @current_user, list: new_list, has_accepted: true)
    new_list.id
  end

  def archive_original_items
    return unless move_requested?

    items.each(&:archive)
  end

  def fetch_items
    item_ids = item_ids_order
    items_relation = list.list_items.where(id: item_ids)

    # Load items to verify they all exist
    loaded_items = items_relation.to_a

    raise ActiveRecord::RecordNotFound unless item_ids.count == loaded_items.count

    # Return relation for use in other methods
    items_relation
  end

  def items_with_fields
    @items_with_fields ||= fetch_items_with_fields
  end

  def fetch_items_with_fields
    # items call ensures @item_ids_order is set via fetch_items
    # Eager load fields and their configurations to avoid N+1 queries
    items_with_associations = items.includes(list_item_fields: :list_item_field_configuration)
    items_hash = items_with_associations.index_by(&:id)

    # Preserve the order from item_ids parameter
    item_ids_order.map { |item_id| item_with_fields(items_hash[item_id]) }
  end

  def item_with_fields(item)
    item.attributes.symbolize_keys.merge(fields: build_item_fields(item))
  end

  def build_item_fields(item)
    all_fields = item.list_item_fields.not_archived.map do |field|
      config = field.list_item_field_configuration
      field.attributes.symbolize_keys.merge(
        label: config.label,
        position: config.position,
        data_type: config.data_type,
        list_item_id: item.id
      )
    end
    all_fields.sort_by { |f| f[:position] }
  end

  def item_ids_order
    @item_ids_order ||= begin
      ids = @params[:item_ids]
      raise ActiveRecord::RecordNotFound if ids.blank?

      ids.to_s.split(",").map(&:strip).compact_blank
    end
  end

  def fields_to_update
    @fields_to_update ||= extract_fields_to_update
  end

  def extract_fields_to_update
    # Use raw params for fields_to_update to avoid strong parameter issues
    @params.dig(:list_items, :fields_to_update)&.presence
  end

  # Helper methods for cleaner conditionals
  def copy_or_move_requested?
    copy_requested? || move_requested?
  end

  def copy_requested?
    @item_params.dig(:list_items, :copy) == true
  end

  def move_requested?
    @item_params.dig(:list_items, :move) == true
  end

  def update_current_items?
    @item_params.dig(:list_items, :update_current_items) == true
  end

  def should_update_current_items?
    update_current_items?
  end

  def should_create_new_items?
    copy_or_move_requested?
  end

  def should_archive_items?
    move_requested?
  end

  def new_list_name?
    new_list_name.present?
  end

  def existing_list_id?
    existing_list_id.present?
  end

  def new_list_name
    @item_params.dig(:list_items, :new_list_name)
  end

  def existing_list_id
    @item_params.dig(:list_items, :existing_list_id)
  end

  def list
    @list ||= List.find(@params[:list_id])
  end

  def lists
    ListsService.compatible_write_lists(list, @current_user)
  end

  def normalize_params(params)
    return {} if params.blank?

    raw_params = params.respond_to?(:to_unsafe_h) ? params.to_unsafe_h : params.to_h
    raw_params.deep_symbolize_keys
  end
end

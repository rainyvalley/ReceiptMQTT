# Home Assistant script examples: print a shopping list

Two Home Assistant scripts that print the open items of a to-do list:

1. **Plain list**: prints each item with a checkbox.
2. **Grouped list**: asks a conversation agent (for example an LLM integration) to group the items by category, then prints them.

Before you use them:

- Replace `todo.shopping_list` with your own to-do entity (in both places in each script).
- Replace `printer/commands` with your command topic if you changed `MQTT_TOPIC_PREFIX`.
- For the grouped list, replace `conversation.your_agent` with the entity id of your conversation agent.
- About 40 lines of text fit on one receipt by default (about 200 mm). For longer lists, raise `RASTER_HEIGHT_PX` (see [Long receipts](../README.md#long-receipts)).

---

## Plain list

```yaml
alias: Print Shopping List
sequence:
  - action: todo.get_items
    target:
      entity_id: todo.shopping_list
    data:
      status: needs_action
    response_variable: shopping_list_response

  - variables:
      shopping_list_message: >
        {%- set items = shopping_list_response['todo.shopping_list']['items'] -%}
        {%- for item in items -%}
        [ ] {{ item['summary'] }}
        {%- if not loop.last -%}
        {{ "\n" }}
        {%- endif -%}
        {%- endfor -%}

  - action: mqtt.publish
    data:
      topic: printer/commands
      payload: |
        {%- set payload = {
          "printer_name": "ReceiptPrinter",
          "title": "Shopping List",
          "message": shopping_list_message
        } -%}
        {{ payload | tojson }}
mode: single
```

---

## Grouped list

```yaml
alias: Print Categorized Shopping List
sequence:
  - action: todo.get_items
    target:
      entity_id: todo.shopping_list
    data:
      status: needs_action
    response_variable: shopping_list_response

  - variables:
      shopping_list_items: >
        {%- set items = shopping_list_response['todo.shopping_list']['items'] -%}
        {%- for item in items -%}
        {{ item['summary'] }}
        {%- if not loop.last -%}
        {{ ", " }}
        {%- endif -%}
        {%- endfor -%}

  - action: conversation.process
    data:
      text: >
        Categorize: {{ shopping_list_items }}
      language: EN
      agent_id: conversation.your_agent
    response_variable: categorized_response

  - variables:
      categorized_message: >
        {%- set categorized_text = categorized_response.response.speech.plain.speech -%}
        {%- set lines = categorized_text.split('\n') -%}
        {%- for line in lines if line.strip() -%}
          {%- if line.startswith('-') and ':' not in line -%}
            [ ] {{ line }}
          {%- else -%}
            {{ line }}
          {%- endif -%}
        {%- if not loop.last -%}
        {{ "\n" }}
        {%- endif -%}
        {%- endfor -%}

  - action: mqtt.publish
    data:
      topic: printer/commands
      payload: |
        {%- set payload = {
          "printer_name": "ReceiptPrinter",
          "title": "Categorized Shopping List",
          "message": categorized_message
        } -%}
        {{ payload | tojson }}
mode: single
```

The grouping depends on the agent's reply. Lines starting with `-` (and without a `:`) get a checkbox; other lines, such as category headings, print as they are.

---

## Example output

Plain list:

```plaintext
[ ] Milk
[ ] Bread
[ ] Apples
[ ] Sausages
```

Grouped list:

```plaintext
Dairy:
[ ] - Milk
Bakery:
[ ] - Bread
Fruit:
[ ] - Apples
Meat:
[ ] - Sausages
```

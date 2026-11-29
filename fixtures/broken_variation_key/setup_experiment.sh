#!/bin/sh
flagsmith feature create checkout_button --value control --enabled
flagsmith feature variant add checkout_button \
  --value "Green Button" \
  --weight 0

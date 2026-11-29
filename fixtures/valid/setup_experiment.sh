#!/bin/sh
flagsmith feature create checkout_button --value control --enabled
flagsmith feature variant add checkout_button --value green --key green --weight 0
